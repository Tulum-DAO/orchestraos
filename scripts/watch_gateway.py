"""Fork B watch gateway — the only endpoint the OrchestraUltra watch app talks to.

Free-provisioning (no $99, no Push entitlement) means the watch cannot receive
APNs pushes. Instead it POLLS this gateway for pending approvals and fires a
LOCAL notification (which needs no paid entitlement) carrying the native APPROVAL
category, then POSTs the tapped answer back here.

Exposed publicly via `tailscale funnel` (so the Watch Ultra reaches it on
cellular). Every route requires a bearer token (constant-time compared); TLS is
terminated on this VPS by Tailscale, so approval content stays encrypted to the
box. The token lives at ~/.config/jarvis/watch-gateway-token (chmod 600);
generate with `python3 watch_gateway.py --make-token`.

Routes:
  GET  /pending-approvals -> pending approval_requests rows (id, from_agent,
                             question, options, created_at)
  POST /approval-answers  -> {id, answer, text?} -> record_answer + fire_resume
                             (id-bound + answer-once; coexists with the ntfy
                              listener writing the same ledger)
  GET  /history           -> answered decisions, newest-first (?limit=, iOS
                             history surface; additive, read-only)
  GET  /approvals/{id}    -> one full ledger row (detail screens)
  GET  /agents            -> fleet liveness (registry ∩ tmux ∩ activity), 5s cache
  GET  /projects          -> client command-center projection (state/clients/*)
  GET  /pipeline          -> deals by stage from client.json
  GET  /briefing          -> deltas for the Arturo briefing (?since= ISO ts)
  GET  /health            -> {ok, pending}
  PUT  /push/token        -> the app registers its APNs token (bound to the caller)
  DELETE /push/token      -> Forget (rev-guarded; see push_tokens.py)

P1 endpoints (spec docs/orchestraos-full-spec.md §7.2) are ALL additive +
read-only; the v1 watch contract above is frozen.

Nothing here runs automatically — starting it (under tmux/systemd) + turning on
funnel is an explicit step.
"""
from __future__ import annotations
import os, re, sys, json, hmac, hashlib, secrets
from pathlib import Path
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from approval_schema import ApprovalStore
from questionnaire_schema import QuestionnaireStore
from attention_store import AttentionStore
import approval_resume
import questionnaire_resume
import pane_lock
import inject_journal
import logging
import inspect
# Module logger for the voice-lane endcall/fallback paths (fixes the `log` NameError:
# 4 log.{info,warning,error} calls in the 2840-2892 endcall region referenced an
# undefined `log`, so the Arturo finalize FALLBACK path crashed instead of logging —
# ios-watch-dev caught it 2026-08-25; only fired on the error path, hence latent).
log = logging.getLogger("watch_gateway")
try:
    from services.arturo.gemini_live_bridge import GeminiLiveSession
except Exception as _e:
    GeminiLiveSession = None

TOKEN_FILE = Path(os.environ.get("WATCH_GATEWAY_TOKEN_FILE",
                                 os.path.expanduser("~/.config/jarvis/watch-gateway-token")))
GATEWAY_HOST = os.environ.get("WATCH_GATEWAY_HOST", "127.0.0.1")
GATEWAY_PORT = int(os.environ.get("WATCH_GATEWAY_PORT", "9091"))


def gateway_token() -> str:
    try:
        return TOKEN_FILE.read_text().strip()
    except OSError:
        return ""


# ---------------------------------------------------------------------------
# Device-scoped authorization (gm ruling 2026-10-05).
#
# Before this, 48 handlers each called `_authorized(request)` against ONE fleet-wide bearer
# and there was no middleware. Two consequences, and the second is the worse one:
#   * every paired device held the full fleet token, so the Quest's "no inject" gate was a
#     promise its own UI made rather than anything the server enforced;
#   * a NEW route got full gateway power the moment its author copied that one line.
#
# So authorization moves to ONE middleware with an explicit route -> verb table, and the
# table DEFAULTS TO DENY: a route with no entry is refused, not allowed. `test_every_route_
# declares_a_scope` then makes adding a route without deciding its scope FAIL THE BUILD,
# which is the part that actually keeps this honest a year from now.
#
# `_authorized()` is kept and re-pointed at the principal the middleware resolved, so all 48
# call sites stay correct as defence in depth instead of being rewritten (and a device token
# would otherwise 401 against them, since they compared only the fleet bearer).

from scripts.device_tokens import VERBS as _ALL_VERBS

_PUBLIC = None          # no bearer required

#: (METHOD, canonical path) -> required verb, or _PUBLIC.
#: Read the verbs as BLAST RADIUS, not as HTTP method: `read` means "cannot affect anything
#: outside the caller's own view", which is why the two self-report writes live there.
ROUTE_SCOPES: dict[tuple[str, str], str | None] = {
    # --- unauthenticated by necessity -------------------------------------------------
    ("GET", "/gateway/identity"): _PUBLIC,    # a phone probes this BEFORE it has a token
    ("POST", "/pair/exchange"): _PUBLIC,      # the caller has no token; that is what it wants

    ("GET", "/health"): _PUBLIC,              # liveness for the launcher/watchdog
    # One-button Connect (contract/notes/connect.md). A browser on its way to or back from the provider carries no
    # bearer, so these two are public IN THE ROUTE SENSE only: GET start takes a single-use launch token (or, with
    # ?card=, the owner's Tailscale identity through Serve), the callback the single-use state plus the binding
    # cookie. Both refuse any request that came through Tailscale Funnel.
    ("GET", "/connect/{provider}/start"): _PUBLIC,
    ("GET", "/connect/{provider}/callback"): _PUBLIC,

    # --- read ------------------------------------------------------------------------
    ("GET", "/gateway/capabilities"): "read",
    ("GET", "/menu-instance"): "read",
    ("GET", "/pending-approvals"): "read",
    ("GET", "/history"): "read",
    ("GET", "/approvals/{id}"): "read",
    ("GET", "/connect/episodes/{id}"): "read",          # a Connect episode's outcome: no secret in it
    ("GET", "/agents"): "read",
    ("GET", "/agent-model"): "read",
    # The seat's subagent tree and one subagent's own log: read, like /agents and /transcript.
    ("GET", "/agent-tree"): "read",
    ("GET", "/subagent-transcript"): "read",
    # Mail waiting for an agent and why (scripts/deliver_now.py): seeing it is read.
    ("GET", "/held"): "read",
    # The read-only inter-agent thread (scripts/agent_thread.py): watching mail between agents is read, as reading
    # an agent's own /transcript (where that mail is typed) is. Both ends must be registered seats; a process's
    # report and a JSON body are never served, only their one-line form. A conscious choice, gm GO msg_b034ef1a.
    ("GET", "/agent-thread"): "read",
    ("GET", "/agent-thread/pairs"): "read",
    # Plan usage per provider (scripts/usage_meter.py). Its own verb, reserved in pairing for it:
    # how much of a paid plan is left is not something every read-only device needs.
    ("GET", "/usage"): "usage",
    ("GET", "/projects"): "read",
    ("GET", "/people"): "read",
    ("GET", "/people/{person_id}"): "read",
    ("GET", "/pipeline"): "read",
    ("GET", "/briefing"): "read",
    ("GET", "/away"): "read",
    # The "Now" tray (scripts/away.py tray; contract now-tray v1.4). Reading it is read. It shares ONE last look and
    # ONE return window for the person across web, phone and watch: POST /away/look is a self-report like /presence
    # (it moves only when the caller says it looked, and the return it opens or closes is that person's own view).
    ("GET", "/away/tray"): "read",
    ("GET", "/away/look"): "read",
    ("POST", "/away/look"): "read",
    ("GET", "/away/tray/person/{person_id}"): "read",
    ("GET", "/away/tray/backlog"): "read",
    # Person briefs (contract now-tray v1.6; intake-dev's accountability.briefs): reading one is read, as the tray is.
    # POST .../seen is a self-report like POST /away/look: it stamps that the person opened the brief (last_seen) and
    # refreshes that one brief, nothing else.
    ("GET", "/brief/{person_key}"): "read",
    ("POST", "/brief/{person_key}/seen"): "read",
    # An act (done / dismiss / snooze / less_like_this / accept_offer) is `read`, like POST /attention/seen: it
    # changes only what the person's own tray shows (on all his devices, which is the point), answers no card (card
    # answers stay on /approval-answers under `approve`) and touches no agent. The one act that will start an agent's
    # work, accept_offer, is checked against `message` inside the handler, the verb that sending work takes, never
    # granted by `read`. TODO(step 2): a done or reasoned dismiss that writes intake-dev's register gets its own check.
    ("POST", "/away/tray/act"): "read",
    ("GET", "/voice-memory"): "read",
    ("GET", "/agent-screen"): "read",
    ("GET", "/transcript"): "read",
    ("GET", "/red-alert/reports"): "read",
    ("GET", "/runtimes/available"): "read",
    ("GET", "/questionnaires"): "read",
    ("GET", "/questionnaires/{id}"): "read",
    ("GET", "/events"): "read",
    # Attention list (one list every surface reads) and its timeout rules. Marking items seen is a
    # self-report like /surface: it changes only the caller's own view. The completion-card accept it
    # can trigger is checked against `approve` inside the handler, never granted by `read`.
    ("GET", "/attention"): "read",
    ("POST", "/attention/seen"): "read",
    ("GET", "/attention/rules"): "read",
    # Supervision (attention part 2a): reading levels, roles, grants and one gate hold is read.
    ("GET", "/supervision"): "read",
    ("GET", "/supervision/roles"): "read",
    ("GET", "/grants"): "read",
    ("GET", "/gate/holds/{id}"): "read",
    ("GET", "/voice-call"): "read",
    ("GET", "/active-voice-call"): "read",
    ("GET", "/voice-calls"): "read",
    ("GET", "/telemetry"): "read",
    ("GET", "/telemetry/{id}"): "read",
    ("GET", "/arturo/health"): "read",
    ("GET", "/arturo/threads"): "read",
    ("GET", "/arturo/threads/{conversation_id}"): "read",
    ("GET", "/arturo/ptt/vendor"): "read",
    ("GET", "/arturo/ptt/voices"): "read",
    ("GET", "/arturo/ptt/voice"): "read",
    # Each agent's avatar look: what every surface draws, so reading it is harmless, like the voice.
    ("GET", "/arturo/avatars"): "read",
    ("GET", "/arturo/avatar"): "read",
    ("GET", "/arturo/assistant/name"): "read",
    # Self-report writes. They mutate ONLY the caller's own view hint: which surface this
    # client is showing, and which agent the operator is looking at. No agent is touched, no
    # approval answered, no provider money spent, and a paired device cannot function without
    # them. NOTE the one real coupling: /presence feeds park-idle's view-protection, so a
    # device can keep an agent from being parked while it claims to be watching it. That is a
    # mild self-inflicted effect, not a fleet action, but it is the reason this is a judgement
    # call rather than an obvious one.
    ("POST", "/surface"): "read",
    ("POST", "/presence"): "read",
    # Push registration is a self-report too: it changes only what THIS caller is sent. A device
    # can register or forget its own tokens and nobody else's (push_tokens.PushTokenStore).
    ("PUT", "/push/token"): "read",
    ("DELETE", "/push/token"): "read",

    # --- approve: answers ON THE OPERATOR'S BEHALF ------------------------------------
    ("POST", "/approval-answers"): "approve",
    ("POST", "/approvals/{id}/discard"): "approve",
    ("POST", "/approvals/{id}/reopen"): "approve",        # reopen a card friday answered by voice: a person's tap
    ("GET", "/auth/status"): "admin",                    # sign in to Claude again from the phone (admin device only)
    ("POST", "/auth/start"): "admin",
    ("POST", "/auth/code"): "admin",
    # A secure form's values, typed in the app. `approve` gets a caller here; the handler then lets only an
    # OPERATOR device through (the fleet bearer, or a device holding owner or admin), never a service token.
    ("POST", "/secret-submit"): "approve",
    # Connect: mint a single-use launch for a connect card. `approve` gets a caller here; the handler then lets
    # only an OPERATOR device through, the same rule as /secret-submit (_is_operator_device).
    ("POST", "/connect/{provider}/start"): "approve",
    ("PUT", "/questionnaires/{id}/draft"): "approve",
    ("POST", "/questionnaires/{id}/submit"): "approve",
    ("POST", "/questionnaires/{id}/discard"): "approve",
    # A timeout rule can answer or close cards for the operator (expire), so writing one is approve.
    ("POST", "/attention/rules"): "approve",
    ("PUT", "/attention/rules/{id}"): "approve",
    ("DELETE", "/attention/rules/{id}"): "approve",
    # Supervision writes decide what an agent may do without asking the operator, so they are approve. A write
    # that changes more than one agent (a role, a project's default role, a role/project/fleet grant) also needs
    # `admin`, checked inside the handler (403 needed_scope admin), so a member device never widens the fleet.
    ("PUT", "/supervision/default"): "approve",
    ("PUT", "/supervision/agents/{agent}"): "approve",
    ("PUT", "/supervision/projects/{key}"): "approve",
    ("POST", "/supervision/roles"): "approve",
    ("PUT", "/supervision/roles/{id}"): "approve",
    ("DELETE", "/supervision/roles/{id}"): "approve",
    ("POST", "/supervision/roles/{id}/duplicate"): "approve",
    ("POST", "/grants"): "approve",
    ("PATCH", "/grants/{id}"): "approve",
    ("DELETE", "/grants/{id}"): "approve",
    # The safety gate's switch and its log (every classified call, redacted) are the server's own: admin.
    ("PUT", "/gate/mode"): "admin",
    ("GET", "/gate/log"): "admin",
    # `approve`. FINAL per gm 2026-10-05T08:34Z ("record it as the final state"), after three
    # rulings as messages crossed: approve+condition (08:02), inject (08:11), then approve
    # confirmed once the guard was shown to exist and be pinned (08:34).
    #
    # It presses Right to page a multi-part AskUserQuestion — navigation only, never Enter and
    # never a digit, so it cannot commit an answer. The capability it grants is "render an
    # approval fully enough to answer it", and a device allowed to answer may page the question.
    #
    # Safe at `approve` ONLY because menu_capture_walk refuses to press a key unless a menu is
    # really on screen: `menu_gone` with no menu, `not_on_part_zero` when the operator is
    # mid-navigation, zero keys in both. Pinned by test_menu_capture_guard.py. The two are ONE
    # decision — remove the guard and this becomes a keystroke primitive for every approve device.
    #
    # It is also load-bearing: quest-orchestra hydrates multi-part menus through it on a
    # read+approve+message headset, which is Shaw's top Quest priority.
    ("POST", "/agent-menu-capture"): "approve",
    # Answer the in-agent menu ON SCREEN by its digit, without waiting for the menu bridge's
    # card (Shaw 2026-10-05: "if we see the menu, tapping an option should just send it").
    # Safe at `approve` for the same reason a card answer is: the gateway RE-READS the pane and
    # presses only a single digit that is a direct option of the single-part, non-permission,
    # non-ambiguous menu the device says it saw (exact options, question containment). Anything
    # else presses ZERO keys. Pinned by test_menu_answer_live.py; one decision with menu_answer_live.
    ("POST", "/menu-answer"): "approve",
    # The MULTI-PART counterpart of /menu-answer. Calls the same durable_first_batch_submit as
    # /agent-key's batch leg, under the SAME MENU_MULTIPART_SUBMIT_ARMED, but ONLY on the durable
    # path: the identity gate binds the replay to the anchor the answer was drafted against, and
    # there is NO pane-only fallback (that leg has no anchor, so no identity gate). Own-words text
    # is a separate arm (MENU_MULTIPART_TEXT_ARMED).
    ("POST", "/menu-submit"): "approve",
    # --- message ---------------------------------------------------------------------
    ("POST", "/agent-message"): "message",
    # Push one waiting card to the person's devices (APNs). The words come from the ledger, so a caller can only
    # make a real pending card buzz, at most three alerts a minute (scripts/apns_sender.BurstCap).
    ("POST", "/push/send"): "message",
    # Switch an agent's model (scripts/agent_model.py). A person's surface only, checked in the
    # handler: the scope alone would let the fleet token agents hold switch any seat.
    ("PUT", "/agent-model"): "message",
    # Releasing waiting mail early sends it, so it takes the same verb as sending.
    ("POST", "/deliver-now"): "message",
    # Wake a seat the memory ceiling parked when its chat is opened (thin proxy to the API's POST
    # /api/agents/:id/wake). Mail to a parked seat already wakes it, so this is the same verb as sending.
    ("POST", "/agent-wake"): "message",
    # Submitting a person's message the CLI already holds in its queue (ctrl+x ctrl+s) sends it, the same verb.
    # A person's surface only, checked in the handler.
    ("POST", "/agent-send-now"): "message",
    # Whether a queued message has gone (ids and a time, never words): the fallback a client reads once on reconnect.
    ("GET", "/agent-message-state"): "read",
    ("POST", "/upload"): "message",
    # Read a sent file back for chat previews. HEAD is its own method to the middleware, so it is
    # declared too, or it would 403 as "route declares no scope".
    ("GET", "/upload/{name}"): "read",
    ("HEAD", "/upload/{name}"): "read",
    # --- code: a file from an allowlisted agent's working folder (scripts/agent_file.py) ---
    ("GET", "/agent-file"): "code",
    # --- the register peer (friday): device-only verbs, tailnet only (handlers refuse Funnel and other peers) -----
    ("GET", "/register/open"): "register",
    ("GET", "/register/cards"): "register",
    ("GET", "/register/ingest"): "register",
    ("GET", "/register/check"): "register",
    ("GET", "/register/obligation/{id}"): "register",
    ("GET", "/register/item/{id}"): "register",
    ("POST", "/register/commission"): "commission",
    ("POST", "/register/status"): "commission",
    ("POST", "/register/card"): "commission",
    ("POST", "/register/decide"): "decide",
    ("POST", "/register/obligation"): "decide",
    ("GET", "/transcripts/find"): "transcripts",
    ("GET", "/transcripts/pull"): "transcripts",
    ("HEAD", "/agent-file"): "code",

    # --- inject: PRESSES KEYS IN A LIVE PANE ------------------------------------------
    ("POST", "/agent-key"): "inject",
    ("POST", "/agent-interrupt"): "inject",
    # Dev round trip for a headless seat: stops its headless process and runs its TUI in the pane (or
    # back): the same class as the stop button, a seat's process, never an answer or a message.
    ("POST", "/agent-dev"): "inject",
    ("POST", "/agent-suggest"): "inject",

    # --- ptt: the relay voice path -------------------------------------------------------
    # A call on these routes runs Arturo's read-only tool allowlist (look things up, message agents
    # as Arturo, marked unverified), unless its caller holds `owner` or is the fleet bearer: the
    # gateway stamps the caller (_arturo_principal_headers) and Arturo records it for the call. Not a
    # mild scope even so. See device_tokens.VERBS before granting it to anything.
    # Split out of `voice` because `voice` was too coarse for a headset. It also reached the
    # FLEET-WIDE vendor and voice-id writes below, so a device granted `voice` just to speak
    # could switch what EVERY conversation on this box uses. Least privilege: a headset gets
    # `ptt`, which buys a turn of speech and no configuration at all.

    # --- voice: the live AUDIO surfaces; every call SPENDS REAL PROVIDER MONEY ----------
    # Typed Arturo chat is NOT voice (operator ruling 2026-10-09: "chatting with Arturo does not need
    # the voice permission; a live voice mode does"). A typed turn from a paired device is stamped
    # device:<id> and runs Arturo's non-fleet allowlist (arturo-proxy.py _NON_FLEET_ALLOWED), whose
    # strongest act is an agent message marked unverified, which POST /agent-message already grants
    # under `message`. So the typed routes take `message`; live audio (/live, /arturo/transcribe) and
    # push-to-talk keep their own verbs. DEC-1791555859906550 (claude-peer + agy, APPROVE).
    ("GET", "/live"): "voice",
    ("POST", "/arturo/ptt"): "ptt",
    ("POST", "/arturo/text"): "message",
    ("POST", "/arturo/text/stream"): "message",
    ("POST", "/arturo/text/prewarm"): "message",
    ("POST", "/arturo/threads/{conversation_id}/jobs/{job_id}/cancel"): "message",
    # Close one of Arturo's choice cards without answering it (it stays in the thread): like cancelling a job.
    ("POST", "/arturo/threads/{conversation_id}/cards/{card_id}/dismiss"): "message",
    # Rename a chat: a device may rename the chats it started (Arturo checks whose it is), like dismissing a card.
    ("PATCH", "/arturo/threads/{conversation_id}"): "message",
    # Delete a chat and every copy of it: admin only (and Arturo itself takes it only from the dashboard).
    ("DELETE", "/arturo/threads/{conversation_id}"): "admin",
    ("POST", "/arturo/transcribe"): "voice",
    ("POST", "/arturo/ptt/stream/audio"): "ptt",
    ("GET", "/arturo/ptt/stream/events"): "ptt",
    ("POST", "/arturo/ptt/stream/end"): "ptt",
    # Native GPT-Live from the iOS/Mac app (and the Quest, bearer in the subprotocol): the call itself.
    ("GET", "/arturo/gptlive/ws"): "ptt",
    # DEVICE call lifecycle, not an admin op. gm msg_7d0c4b4c, with ipad-dev's by-effect proof: a
    # device ends every relay call with POST /voice-call-ended then /stream/end. I first filed it
    # `admin` alongside the fleet-wide voice CONFIG writes because all three are POST/PUT under the
    # voice surface — the wrong axis. Vendor and voice-id are settings for the WHOLE BOX; ending a
    # call is something the caller does to its OWN call. Blast radius, not URL shape.
    ("POST", "/voice-call-ended"): "ptt",
    # Arturo's voice and voice ENGINE, for every device. Base verb `admin`, but these two rows ALSO
    # accept `voice` or `ptt`: see ROUTE_ANY_OF below (gm rulings msg_f3c2cec6 + msg_40832c2d).
    ("PUT", "/arturo/ptt/vendor"): "admin",
    ("PUT", "/arturo/ptt/voice"): "admin",
    # An agent back to the install's voice: admin only, like the avatar (no any-of widening).
    ("DELETE", "/arturo/ptt/voice"): "admin",
    # An agent's avatar look shows on every device for everyone: a setting for the whole box, like the
    # voice, but with no any-of widening (nothing but an admin changes it).
    ("PUT", "/arturo/avatar"): "admin",
    ("DELETE", "/arturo/avatar"): "admin",
    ("PUT", "/arturo/assistant/name"): "admin",
    ("DELETE", "/arturo/assistant/name"): "admin",


    # --- admin: fleet-wide effect -----------------------------------------------------
    # (PUT /arturo/ptt/vendor and /voice sit above with base `admin`; ROUTE_ANY_OF widens exactly
    # those two. The GETs stay `read`.)
    ("POST", "/red-alert/report"): "admin",
    # New Agent from a paired device (the web form's "+", ported to iOS/macOS): creating a seat
    # and probing CLIs are fleet-wide acts; the parent list names every registered seat.
    ("POST", "/agents/new"): "admin",
    ("GET", "/agents/new/parents"): "admin",
    ("POST", "/runtimes/available/refresh"): "admin",
    ("POST", "/telemetry"): "admin",
    # A live terminal into a seat's pane (the Mac's Dev mode, the web's xterm through the gateway):
    # unlimited keystrokes, so the shell-grade admin verb. The handler refuses the fleet bearer
    # outright: that credential identifies no device to audit.
    ("GET", "/terminal/ws"): "admin",
    # The only route that MINTS a credential. `admin` so the TABLE states that it is privileged —
    # I first wrote it as _PUBLIC "because the handler checks the principal", and
    # test_the_only_public_routes_are_the_three_that_must_be caught it, correctly: a route whose
    # requirement lives only in its handler is invisible to anyone reading the table, which is the
    # authorization-by-copy-paste problem this middleware exists to end.
    # The handler ALSO refuses any principal that is not the fleet bearer (condition d, no chains),
    # so a device granted `admin` by hand still cannot mint. Two gates, stated in two places.
    ("POST", "/device/upgrade"): "admin",
    ("POST", "/device/revoked"): "admin",                # the API asks for the revoke receipt (API peer only)
}


# WebSocket bearer in Sec-WebSocket-Protocol (Quest GPT-Live): a browser or
# WebView WebSocket cannot set Authorization, so on the routes listed here ONLY, the device token may
# arrive as the subprotocol "orchestra.bearer.<token>", offered BESIDE "orchestra.v1". DEVICE tokens only (never the fleet bearer), same
# scope and owner stamp as the header. The server selects and echoes ONLY "orchestra.v1": the token is never
# reflected in the response. Never a ?token=. Never logged: the access/refusal logs carry no headers, and an
# upgrade offering a bearer WITHOUT "orchestra.v1" is refused BEFORE the handshake, because aiohttp's "client
# protocols don't overlap" warning prints the whole offered list (web_ws), token included.
WS_BEARER_PREFIX = "orchestra.bearer."
WS_SUBPROTOCOL = "orchestra.v1"
WS_PROTOCOL_BEARER_ROUTES = frozenset({("GET", "/arturo/gptlive/ws")})
assert WS_PROTOCOL_BEARER_ROUTES <= set(ROUTE_SCOPES), "a protocol-bearer route must declare a scope"


def _route_key(request):
    """(METHOD, canonical route) or (METHOD, None). Never raises: the auth path also runs on handler
    unit tests' request doubles, which carry headers only."""
    route = getattr(getattr(request, "match_info", None), "route", None)
    canonical = getattr(getattr(route, "resource", None), "canonical", None)
    return (str(getattr(request, "method", "") or "").upper(), canonical)


def _offered_ws_bearer_protocols(request):
    raw = request.headers.get("Sec-WebSocket-Protocol", "")
    return [p.strip() for p in raw.split(",") if p.strip().startswith(WS_BEARER_PREFIX)]


def _ws_protocol_bearer(request):
    """The token from EXACTLY ONE offered "orchestra.bearer.<token>" subprotocol on an allowed route's
    WebSocket upgrade, else None (none, several, wrong route, not an upgrade: fail closed)."""
    if not request.headers.get("Sec-WebSocket-Protocol"):
        return None                        # the common case: no subprotocol offered at all
    if _route_key(request) not in WS_PROTOCOL_BEARER_ROUTES:
        return None
    if request.headers.get("Upgrade", "").lower() != "websocket":
        return None
    offered = _offered_ws_bearer_protocols(request)
    if len(offered) != 1 or not _offers_ws_subprotocol(request):
        return None
    token = offered[0][len(WS_BEARER_PREFIX):]
    return token or None


def _offers_ws_subprotocol(request):
    raw = request.headers.get("Sec-WebSocket-Protocol", "")
    return WS_SUBPROTOCOL in [p.strip() for p in raw.split(",")]


def _ws_offers_protocols_without_v1(request):
    """True when the upgrade offers ANY subprotocol but not "orchestra.v1": nothing could be selected, so
    aiohttp would log the whole offered list, which may hold a token (also a mis-cased or second-line bearer,
    security review 10-16 (c)). The handler refuses this before prepare(); no protocols at all is fine."""
    raw = request.headers.get("Sec-WebSocket-Protocol", "")
    return bool(raw.strip()) and not _offers_ws_subprotocol(request)


def _device_store():
    from pathlib import Path as _P
    from scripts.device_tokens import DeviceStore
    base = os.environ.get("ORCHESTRA_DIR") or str(_P.home() / ".orchestra")
    return DeviceStore(_P(base) / "state" / "devices")


def resolve_principal(request) -> dict | None:
    """Bearer -> {id, label, scopes}, or None.

    The fleet token resolves to scope ['*'] so Shaw's phone and watch keep working UNCHANGED
    until he migrates them — one branch here, not a special case per route. It is labelled
    rather than hidden, because it is the one remaining all-powerful credential and nobody
    should have to remember that."""
    from scripts.device_tokens import ALL_SCOPES, LEGACY_LABEL
    got = request.headers.get("Authorization", "")
    if got:
        if not got.startswith("Bearer "):
            return None
        token = got[len("Bearer "):]
    else:
        # Only on a WS_PROTOCOL_BEARER_ROUTES upgrade with no Authorization header: the subprotocol bearer.
        token = _ws_protocol_bearer(request)
        if token:
            return _device_principal(token)        # DEVICE tokens only: never the fleet bearer
    if not token:
        return None
    expected = gateway_token()
    if expected and hmac.compare_digest(token, expected):
        return {"id": "legacy", "label": LEGACY_LABEL, "scopes": list(ALL_SCOPES)}
    return _device_principal(token)


def _device_principal(token):
    try:
        rec = _device_store().resolve(token)
    except Exception as e:  # noqa: BLE001 — an unreadable store must not authenticate anyone
        log.warning(f"device store unreadable, refusing: {e}")
        return None
    if not rec:
        return None
    try:
        _device_store().touch(rec["id"])
    except Exception:  # noqa: BLE001 — last_seen is bookkeeping, never a gate
        pass
    return {"id": rec["id"], "label": rec.get("label") or "", "scopes": list(rec.get("scopes") or [])}


# The ONLY rows that accept more than one verb, listed in full. Not a general widening: a route
# not named here needs exactly its ROUTE_SCOPES verb. gm ruling msg_40832c2d (2026-10-10, the
# operator's pick "Let 'voice' change it"): Arturo's voice and voice engine can be changed from
# any surface and apply to all of them. The operator's Mac holds `voice` but not `ptt`, the Quest
# holds `ptt` but not `voice`, so both must work, and nothing that worked before (`admin`) loses
# access. Every write is audited with the caller the gateway resolved (_voice_config_headers).
# test_gateway_scopes pins this map, and the admin / ptt / voice rows, exactly.
ROUTE_ANY_OF = {
    ("PUT", "/arturo/ptt/vendor"): ("voice", "ptt", "admin"),
    ("PUT", "/arturo/ptt/voice"): ("voice", "ptt", "admin"),
}


def accepted_scopes(method: str, canonical: str) -> tuple:
    """Every verb that lets a caller through this route: the ROUTE_ANY_OF set when the route is
    named there, else exactly its ROUTE_SCOPES verb. KeyError for an undeclared route."""
    key = (method.upper(), canonical)
    return ROUTE_ANY_OF.get(key) or (ROUTE_SCOPES[key],)


def required_scope(request):
    """The verb this request needs. Raises KeyError when the route declares none, which the
    middleware turns into a REFUSAL rather than a free pass."""
    route = getattr(request.match_info, "route", None)
    resource = getattr(route, "resource", None)
    canonical = getattr(resource, "canonical", None)
    if canonical is None:
        return _PUBLIC          # unmatched: let aiohttp answer 404, do not invent a 403
    return ROUTE_SCOPES[(request.method.upper(), canonical)]


def scope_middleware_factory():
    from aiohttp import web
    from scripts.device_tokens import scopes_allow

    @web.middleware
    async def scope_middleware(request, handler):
        try:
            needed = required_scope(request)
        except KeyError:
            # DEFAULT DENY. A route nobody classified is not a route anybody may call.
            log.warning(f"refusing {request.method} {request.path}: no scope declared for it")
            return _json({"ok": False, "error": "route declares no scope"}, status=403)
        principal = resolve_principal(request)
        request["principal"] = principal
        if needed is _PUBLIC:
            return await handler(request)
        if principal is None:
            return _json({"ok": False, "error": "unauthorized"}, status=401)
        canonical = request.match_info.route.resource.canonical
        accepted = accepted_scopes(request.method, canonical)
        if not any(scopes_allow(principal["scopes"], v) for v in accepted):
            # needed_scope stays ONE string (clients show it); a multi-verb route also lists
            # every verb that would have been accepted.
            body = {"ok": False, "error": "forbidden",
                    "needed_scope": accepted[0], "scopes": principal["scopes"]}
            if len(accepted) > 1:
                body["accepted_scopes"] = list(accepted)
            return _json(body, status=403)
        return await handler(request)

    return scope_middleware


def _resolved_principal(request):
    """(did_the_middleware_run, principal). Defensive because a handler is also called
    directly by unit tests with a request DOUBLE that is not a Mapping — `"x" in request`
    raises TypeError on those, and an authorization helper must not blow up on the shape of
    its argument."""
    try:
        if "principal" in request:
            return True, request["principal"]
    except TypeError:
        pass
    return False, None


def _authorized(request) -> bool:
    """True when the caller authenticated AS ANY principal — the fleet bearer or a device.

    The SCOPE decision belongs to the middleware, which has already run by the time a handler
    asks this. Kept (rather than deleted from 48 handlers) as defence in depth: if a future
    route is somehow reached without the middleware, this still refuses an anonymous caller.
    It had to change, not just stay: it compared only the fleet bearer, so a legitimately
    scoped device token would have failed every one of those 48 checks.

    Falls back to a direct fleet-token comparison when no middleware ran, which keeps unit
    tests that call a handler directly honest instead of silently unauthorized."""
    resolved, principal = _resolved_principal(request)
    if resolved:
        return principal is not None
    return resolve_principal(request) is not None


def _json(obj, status=200):
    from aiohttp import web
    return web.json_response(obj, status=status)


# GZIP (gm msg_cab150a4, 12-15: the watch showed "Can't reach the gateway"). GET /pending-approvals went out as 214 KB
# of plain JSON even with Accept-Encoding: gzip; over the phone relay (~35-40 KB/s) a fetch took 5-6 s and two met the
# watch's 12 s timeout. A JSON body of GZIP_MIN_BYTES or more is gzipped when the client accepts gzip; a smaller one,
# a client that does not ask, a stream, a file or a body already encoded goes out exactly as before.
GZIP_MIN_BYTES = 20 * 1024


def _accepts_gzip(header) -> bool:
    """True when Accept-Encoding gives gzip a q above 0: its own entry (gzip or x-gzip) when it names one, else "*".
    "gzip;q=0" is a refusal even beside "*" (RFC 9110 12.5.3: the specific entry wins)."""
    named = star = None
    for part in str(header or "").split(","):
        name, _, params = part.strip().partition(";")
        name = name.strip().lower()
        if name not in ("gzip", "x-gzip", "*"):
            continue
        q = 1.0
        for p in params.split(";"):
            k, _, v = p.strip().partition("=")
            if k.strip().lower() == "q":
                try:
                    q = float(v)
                except ValueError:
                    q = 0.0
        if name == "*":
            star = q
        else:
            named = q if named is None else max(named, q)
    q = named if named is not None else star
    return q is not None and q > 0


def gzip_middleware_factory():
    from aiohttp import web

    @web.middleware
    async def gzip_middleware(request, handler):
        resp = await handler(request)
        # Only a whole JSON body not yet sent: never a StreamResponse (SSE, ws), a FileResponse (uploads, byte ranges)
        # or a response a handler already encoded.
        if (type(resp) is not web.Response or resp.prepared or resp.content_type != "application/json"
                or "Content-Encoding" in resp.headers or not isinstance(resp.body, (bytes, bytearray))
                or len(resp.body) < GZIP_MIN_BYTES):
            return resp
        vary = resp.headers.get("Vary", "")
        if "accept-encoding" not in vary.lower():
            resp.headers["Vary"] = f"{vary}, Accept-Encoding" if vary else "Accept-Encoding"
        if _accepts_gzip(request.headers.get("Accept-Encoding")):
            resp.enable_compression(web.ContentCoding.gzip)
        return resp

    return gzip_middleware


def _evidence(r):
    """Parse the evidence JSON col; None for plain approvals. Dual-use: completion
    rows carry the done-brief (§3.4); commitment human_task rows carry
    {"due_ts","due_source"} for the countdown chip (DEC-1789352893701528)."""
    ev = r.get("evidence")
    if isinstance(ev, str) and ev:
        try: ev = json.loads(ev)
        except ValueError: return None
    # evidence.link rides out only as the checked top-level `link` (card_link), never raw in here.
    import card_link
    return card_link.strip_evidence(ev) if isinstance(ev, dict) else None


# The menu column parser lives in menu_parse (dependency-free, so approval.py's pending feed can use it
# without importing this module). Kept under its old name for every caller here and in tests.
from menu_parse import parse_menu as _menu, pane_question as _pane_question, q_norm as _q_norm_shared  # noqa: E402


# §1a answer-payload validation matrix. Returns an error string (→ 400) or
# None when the option answer is valid for this row. The gateway is the
# type-safety gate (§6a): option_n must be a *string* digit index matching a
# real captured option, before it ever reaches /agent-key.
ANSWER_TEXT_MAX = 2000


def _validate_option_answer(row, option_n, answer_text):
    if row.get("kind") != "menu":
        return "answer 'option' is only valid on menu rows"
    menu = _menu(row) or {}
    # AMBIGUOUS CAPTURE (live incident 2026-10-05): the parser stamps
    # `ambiguous_options` when a capture's option numbers are NOT unique, which proves it
    # merged distinct option groups. Answering is a DIGIT, so on such a row the digit the
    # operator saw is not the digit that fires. Refuse server-side, which protects every
    # surface at once instead of requiring a guard in each client.
    if menu.get("ambiguous_options"):
        return ("this menu capture is ambiguous (duplicate option numbers) \u2014 "
                "re-capture it before answering")
    opts = menu.get("options") or []
    if not isinstance(option_n, str) or not option_n.isdigit():
        return "option_n must be a stringified digit"
    opt = next((o for o in opts if isinstance(o, dict) and o.get("n") == option_n), None)
    if opt is None:
        return f"option_n {option_n} does not match a captured option"
    input_kind = opt.get("input_kind") or "direct"
    if input_kind == "chat":
        return "chat options are not answerable here — open the agent chat"
    # R7 (§3.2): answer_text is ALWAYS legal (≤2000) on any option. free_text
    # REQUIRES it; direct treats it as commentary (stored, digit still fires).
    if answer_text and len(answer_text) > ANSWER_TEXT_MAX:
        return f"answer_text exceeds {ANSWER_TEXT_MAX} chars"
    if input_kind == "free_text" and not answer_text and not _gate_text_optional(row):
        return "answer_text required for a free_text option"
    # A menu bridged from an agent's terminal takes a pick OR words: the digit fires the option and only the
    # write-in row carries words, so words sent with another pick would be kept as a note the agent never sees.
    # A card an agent posts itself takes both (its words reach the agent with the answer).
    # The one exception is an option that takes a NOTE (`notes`, stamped by menu_structured on a Claude preview
    # menu): the note is typed into that option's own notes field and reaches the agent with the pick
    # (menu_resume_note). It is one line, because Enter in that field submits the pick.
    if answer_text and input_kind != "free_text" and _is_terminal_menu(row):
        if opt.get("notes") is not True:
            return "pick an option or type your own answer, not both"
        if not note_is_one_line(answer_text):
            return "a note is one line of text (no line breaks or control characters)"
    return None



# ---------------------------------------------------------------------------
# A card write-in that is a question (gm msg_bd1ba385, GO A msg_72867f73). Only a person's words on an agent-posted
# menu card's free-text option, ending in "?", are read as a question; every other answer is recorded as before.
# A terminal menu (the menu bridge) is never one: the agent's screen needs its keystroke. A wrong call costs only a
# routed question: the card is still pending and his pick still lands.
# ---------------------------------------------------------------------------
_QUESTION_TAIL = re.compile(r"\?[\s\"'\)\]\u201d\u2019\u00bb]*$")
CARD_QUESTION_MAX_ASKED = 20


def _is_question_words(text):
    t = (text or "").strip()
    return bool(t) and bool(_QUESTION_TAIL.search(t))


def _is_card_question(row, option_n, text, answered_by, surface=None):
    if row is None or row.get("kind") != "menu" or row.get("status") != "pending":
        return False
    if answered_by != "operator" or _is_terminal_menu(row) or _is_gate_row(row):
        return False
    # friday relays spoken words and reads a pending card as refused (review #1089 r1); a reply card's write-in is an
    # edit of the reply, never a question to its author
    if surface == "friday_voice" or _is_reply_card(row):
        return False
    if option_n is None or option_n != _free_text_option_n(row):
        return False
    return _is_question_words(text)


def _is_reply_card(row):
    try:
        import send_approval
        return send_approval.payload_of(row) is not None
    except Exception:  # noqa: BLE001 -- unreadable: not a reply card
        return False


def _operator_name():
    """The operator's own name, as the API's callContext.operatorName reads it (the operator_store name fact,
    <data dir>/state/arturo/operator.json); else None, and the caller says "the operator". Mail he may read names
    him, never "the operator"."""
    try:
        d = json.loads((Path(ORCH_DIR) / "state" / "arturo" / "operator.json").read_text())
        v = ((d.get("facts") or {}).get("name") or {}).get("value")
        if isinstance(v, str) and v.strip():
            return " ".join(v.split())[:40]
    except Exception:  # noqa: BLE001 -- absent or unreadable: the generic word
        pass
    return None


def _card_question_body(row, text):
    q = (_menu(row) or {}).get("question") or row.get("question") or "(decision)"
    return (f"[CARD QUESTION {row['id']}] On your card '{q}' (still open), {_operator_name() or 'the operator'} asked: {text}\n"
            "Answer him in your chat; the card stays open for his pick. If his words ask for a choice the card does "
            "not offer, retire it and post one that does.")


def _send_card_question(row, text):
    """The question to the card's author as seat mail from approval-loop (the sender of a card's answer record): the
    router delivers it as a machine line, never as a message he typed in that chat. Returns the message id."""
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from msg_store import MessageStore
    short = text if len(text) <= 120 else text[:117] + "..."
    r = MessageStore().send(from_agent="approval-loop", to_agent=row["from_agent"], type="card_question",
                            subject=f"{_operator_name() or 'The operator'} asked about {row['id']} (still open): {short}",
                            body=_card_question_body(row, text), priority="high",
                            metadata={"approval_id": row["id"], "card_question": True})
    return (r or {}).get("id") if isinstance(r, dict) else r


def _route_card_question(store, row, text, *, surface=None, device=None):
    rid = row["id"]
    try:
        mid = _send_card_question(row, text)
    except Exception as e:  # noqa: BLE001 -- not routed: nothing recorded, and he is told so
        print(f"[watch_gateway] card question for {rid} not sent: {e}", file=sys.stderr)
        return {"ok": False, "status": 502, "error": "question_not_sent", "id": rid}
    ev = _evidence_dict(store.get(rid))
    asked = [a for a in (ev.get("asked") or []) if isinstance(a, dict)][-(CARD_QUESTION_MAX_ASKED - 1):]
    asked.append({"text": text, "at": _answer_now_iso(), "surface": surface or "unknown", "message_id": mid})
    store.merge_evidence(rid, "asked", asked)
    return {"ok": True, "status": 200, "applied": False, "asked": True, "id": rid,
            "sent_to": row.get("from_agent"), "message_id": mid}


def _evidence_dict(row):
    try:
        ev = json.loads((row or {}).get("evidence") or "{}")
    except (TypeError, ValueError):
        return {}
    return ev if isinstance(ev, dict) else {}


def _answer_now_iso():
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _gate_text_optional(row):
    """A safety-gate card's "Don't allow" takes optional words (scripts/gate_cards.py)."""
    try:
        import gate_cards
        return gate_cards.deny_text_optional(row)
    except Exception:  # noqa: BLE001
        return False


def _is_terminal_menu(row):
    """A row the menu bridge made from an agent's on-screen menu: origin 'menu_bridge' (where the column exists) or
    the bridge's `menu:<session>:<digest>` op_key."""
    return row.get("origin") == "menu_bridge" or str(row.get("op_key") or "").startswith("menu:")


def _free_text_option_n(row):
    """R7: the n of the row's free_text-class option (the built-in escape a
    free-form answer routes through), or None if the capture has none."""
    menu = _menu(row) or {}
    for o in (menu.get("options") or []):
        if isinstance(o, dict) and (o.get("input_kind") or "direct") == "free_text":
            return o.get("n")
    return None


# ---------------------------------------------------------------------------
# Per-instance permission-prompt identity (DEC-1786771513). A permission prompt's
# content key digest = sha256(session|question)[:16] is NOT unique across
# consecutive same-question prompts ("Do you want to proceed?" repeats). The
# instance ledger adds instance_n: STABLE while the same prompt is on screen,
# BUMPED when one is answered/cleared and a new same-question prompt appears. One
# id then threads all 3 surfaces (chat .id(), approvals perm: id, D2 op_key).
#
# The gateway is the SOLE writer (asyncio-single-threaded; sees both menu
# surfaces + every /agent-key answer). Durable JSON so the D2 cron can READ it.
# FAIL-OPEN everywhere: any ledger error -> fall back to instance_n=1 / base id,
# never break the feed (bound condition #1). instance_n resetting to 1 on a lost
# ledger is benign (one refresh/re-notify, never a stale-armed card).

PERM_INSTANCE_FLAP_GRACE_S = 2.5   # D-C ruling: below the 8s menuHold grace, above one poll
_PERM_INSTANCE_LEDGER = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "..", "state", "perm-instance-ledger.json")


def _load_instance_ledger(path=None):
    """Load the instance ledger. FAIL-OPEN: missing/corrupt -> {} (never raises)."""
    path = path or _PERM_INSTANCE_LEDGER
    try:
        with open(path) as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (FileNotFoundError, ValueError, OSError):
        return {}


import threading as _threading
_INSTANCE_LEDGER_LOCK = _threading.RLock()   # load-modify-save is one critical section


def _save_instance_ledger(path, ledger):
    """Atomic write (never a torn read on a concurrent D2 cron read), through a per-writer temp
    file so two writers can never interleave into one."""
    import tempfile
    try:
        d = os.path.dirname(os.path.abspath(path))
        os.makedirs(d, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=d, prefix=".instance-ledger.", suffix=".tmp")
        with os.fdopen(fd, "w") as f:
            json.dump(ledger, f)
        os.replace(tmp, path)
    except OSError as e:  # noqa: BLE001 — never fatal, but the stale-tap check depends on it
        log.error(f"instance ledger save failed ({path}): {e}; permission answers may be refused")


def _perm_source_identity(session):
    """The agent behind a permission prompt (card_provenance): seat, provider, its current session
    and generation, read from the registry the moment the prompt is first tracked. Never raises."""
    try:
        import card_provenance
        return card_provenance.source_identity(session)
    except Exception as e:  # noqa: BLE001 — provenance never breaks the ledger
        print(f"[watch_gateway] perm provenance failed for {session}: {e}", file=sys.stderr)
        return {}


def _apply_identity(entry, identity):
    """Stamp the source agent onto a ledger entry. `identity` is a dict, or a callable returning one
    (called only here, so an observation that creates nothing reads no registry)."""
    if identity is None:
        return
    try:
        ident = identity() if callable(identity) else identity
        for k, v in (ident or {}).items():
            entry[k] = v
    except Exception:  # noqa: BLE001
        pass


def _instance_step(ledger, session, digest, present, now,
                   answered_signal=False, flap_grace_s=PERM_INSTANCE_FLAP_GRACE_S, identity=None):
    """Advance the (session,digest) instance state by ONE observation. PURE (no
    I/O): mutates `ledger` in place, returns the current instance_n.

    Transitions:
      - never-seen + absent            -> 0 (nothing to track; no entry created)
      - never-seen + present           -> instance_n=1, phase=present
      - present + present              -> STABLE (same instance_n)
      - present + absent + answered    -> phase=gone IMMEDIATELY (an answer is a
                                          confirmed clear; closes the <1s hole)
      - present + absent + not-answered-> gone_since=now; flip to gone only once
                                          absence >= flap_grace_s (a single dropped
                                          scrape must NOT fabricate a new instance)
      - gone + present                 -> NEW instance (instance_n += 1)
    `answered_signal` is set by handle_agent_key on a successful digit send for the
    current prompt, observed in-process (not via a lucky poll).
    `identity` (dict or callable) is stamped onto the entry when an instance is CREATED (the first
    sighting, or a new instance after gone): the agent the prompt came from, at that moment."""
    key = f"{session}|{digest}"
    e = ledger.get(key)
    if e is None:
        if not present:
            return 0
        ledger[key] = {"instance_n": 1, "phase": "present", "answered": False,
                       "last_present_ts": now, "gone_since": None, "first_seen_ts": now}
        _apply_identity(ledger[key], identity)
        return 1
    if present:
        if e.get("phase") == "gone":
            e["instance_n"] = int(e.get("instance_n", 0)) + 1
            e["phase"] = "present"; e["answered"] = False
            e["gone_since"] = None
            e["first_seen_ts"] = now
            _apply_identity(e, identity)
        else:
            e["gone_since"] = None    # seen again: an earlier single miss must not add up with a later one
        e["last_present_ts"] = now
        if answered_signal:
            e["answered"] = True
        return int(e.get("instance_n", 1))
    # absent this observation
    if e.get("phase") != "gone":
        if e.get("answered"):
            e["phase"] = "gone"; e["gone_since"] = now
        else:
            if e.get("gone_since") is None:
                e["gone_since"] = now
            elif (now - e["gone_since"]) >= flap_grace_s:
                e["phase"] = "gone"
    return int(e.get("instance_n", 1))


def _menu_hook_instance(session, menu):
    """The menu's per-call instance (scripts/menu_instance.py: the CLI tool_use_id of the ONE open
    call it belongs to), or None. DEC-1791405753559307 phase 0: emitted, never enforced. Passing
    menu=None resets the session's memo (no menu on screen)."""
    try:
        import menu_instance
        if not menu:
            menu_instance.MEMO.stamp(session, None, {})
            return None
        return menu_instance.instance_for(session, menu)
    except Exception as e:  # noqa: BLE001 — identity is additive; a read must never fail on it
        log.warning(f"menu instance: {session}: {e}")
        return None


def _stamp_instance(session, menu, ledger=None, now=None, answered_signal=False,
                    persist=True):
    """Resolve instance_n for a live permission `menu` and return
    (instance_n, digest). Loads+persists the durable ledger unless a ledger dict
    is injected. FAIL-OPEN: any error -> (1, digest) so the surfaces still get a
    stable-enough id and the feed never breaks."""
    import time as _time
    q = (menu or {}).get("question") or ""
    digest = _perm_digest(session, q, (menu or {}).get("context") or "")
    try:
        now = _time.time() if now is None else now
        own = ledger is None
        if not own:
            n = _instance_step(ledger, session, digest, present=True, now=now,
                               answered_signal=answered_signal,
                               identity=lambda: _perm_source_identity(session))
            return (n or 1), digest
        with _INSTANCE_LEDGER_LOCK:
            led = _load_instance_ledger()
            n = _instance_step(led, session, digest, present=True, now=now,
                               answered_signal=answered_signal,
                               identity=lambda: _perm_source_identity(session))
            if persist:
                _save_instance_ledger(_PERM_INSTANCE_LEDGER, led)
        return (n or 1), digest
    except Exception as e:  # noqa: BLE001 — never let identity break the surface
        print(f"[watch_gateway] instance stamp failed for {session}: {e}", file=sys.stderr)
        return 1, digest


# --- "You can only answer what you could have seen" (single-digit permission answers) ---------
# /agent-key's single-digit path sends a key to whatever prompt is on screen; the apps send no
# card identity with it. So the gateway remembers, per DEVICE and SESSION, what it last SERVED that
# device (the permission instance in /pending-approvals rows or /agent-screen's pending_menu; any
# other menu on /agent-screen is recorded as "other"), and refuses a permission answer unless the
# prompt on screen now is that same instance. Nothing on record (e.g. after a restart) refuses
# too; the app's next poll records one. A digit for a NON-permission menu is refused only when
# this device's latest record for the session is a permission instance (its tap was meant for a
# permission card). "Served" means what this device fetched LAST: a client that fetches right
# before answering (Arturo's voice tool reads /agent-screen first) is always current, so voice
# answers get no protection from this check.
from collections import OrderedDict as _OrderedDict

# The ONE data-dir default is orchestra_cli.settings.data_dir (data-dir sweep S5); orchestra_cli
# lives in this file's checkout, appended (never prepended) so nothing already on the path is shadowed.
if os.path.dirname(os.path.dirname(os.path.abspath(__file__))) not in sys.path:
    sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from orchestra_cli.settings import data_dir as _data_dir  # noqa: E402


_SERVED: "_OrderedDict[tuple, tuple]" = _OrderedDict()
_SERVED_OTHER = "other"
_SERVED_MAX = 2048
_SERVED_TTL_S = 4 * 3600
_SERVED_LOCK = _threading.Lock()


def _menu_fetch_key(request):
    """Which device: the principal, plus the client's X-Client-Install id when it sends one, else
    its User-Agent, because a phone, iPad and watch can share one fleet bearer and must not vouch
    for each other's screens. A phone and an iPad on the same app build share a User-Agent, so
    only the install id tells those two apart."""
    _, principal = _resolved_principal(request)
    if principal is None:
        principal = resolve_principal(request)
    pid = (principal or {}).get("id") or "anon"
    try:
        install = (request.headers.get("X-Client-Install", "") or "").strip()[:64]
        ident = ("install:" + install) if install else ("ua:" + (request.headers.get("User-Agent", "") or ""))
    except Exception:  # noqa: BLE001 — a header-less double
        ident = "ua:"
    return pid + "|" + hashlib.sha256(ident.encode()).hexdigest()[:12]


def _note_served(request, session, instance_id, now=None):
    """Record that this device was just shown `instance_id` for `session`. Bounded (LRU)."""
    import time as _time
    if not session or not instance_id:
        return
    k = (_menu_fetch_key(request), session)
    with _SERVED_LOCK:
        _SERVED[k] = (str(instance_id), _time.time() if now is None else now)
        _SERVED.move_to_end(k)
        while len(_SERVED) > _SERVED_MAX:
            _SERVED.popitem(last=False)


def _current_instance_id(session, menu):
    """'<digest>:<n>' of the permission prompt on screen. The read that found it is a real
    sighting, so it is stamped: a prompt that came back after being answered becomes a NEW
    instance here, even if no surface has polled it yet."""
    n, digest = _stamp_instance(session, menu)
    return f"{digest}:{n}"


def _stale_tap_check_off():
    """The no-restart off switch: while <data dir>/state/menu-stale-tap.off exists, the check
    only LOGS what it would refuse. Read on every request, so it can be flipped in seconds."""
    from pathlib import Path as _P
    base = os.environ.get("ORCHESTRA_DIR") or str(_P.home() / ".orchestra")
    return (_P(base) / "state" / "menu-stale-tap.off").exists()


def _menu_key(session, menu):
    """What a menu IS (session + question + context), for comparing the menu a client rendered,
    or the one checked, with the one on screen now. All whitespace is removed from the question
    as well (the context already ignores it): a re-wrap at another pane width breaks long paths
    and URLs mid-token, and must not make the same menu look different. Comparison only; the
    instance ledger and op_keys keep their own keys."""
    menu = menu or {}
    q = re.sub(r"\s+", "", menu.get("question") or "")
    return _perm_digest(session, q, menu.get("context") or "")


_EXPECT_MAX = 64 * 1024   # far above what the detector captures (120 lines of a pane)


def _structured_menu(session, menu):
    """A deep copy of a live Claude Code menu with the agent's own words laid on (menu_structured: the full
    question, clean labels, details, previews, Recommended as a flag, notes), or None when nothing matched or it
    is a codex/agy/permission menu (their question IS their screen identity). Never raises; never touches `menu`.
    Shaw 2026-12-17 (via ios-watch-dev msg_1e4c5239): the card INSIDE an agent's chat must read like the
    Approvals card, so /agent-screen and /agent-menu-capture serve this, and /agent-key accepts either text."""
    if not isinstance(menu, dict) or menu.get("menu_family") in ("agy", "codex") or menu.get("kind") == "permission":
        return None
    try:
        import copy
        import menu_structured
        m = copy.deepcopy(menu)
        if not m.get("instance"):
            inst = _menu_hook_instance(session, menu)
            if inst:
                m["instance"] = inst
        return m if menu_structured.overlay_from_log(session, m) else None
    except Exception as e:  # noqa: BLE001 — the scrape is served as before
        print(f"[watch_gateway] structured menu ({session}) skipped: {e}", file=sys.stderr)
        return None


def _expect_key(session, expect):
    """The menu key of a client's `expect` {question, context?} (the menu it rendered), or None
    when it sent none or a malformed one."""
    if not isinstance(expect, dict) or not isinstance(expect.get("question"), str):
        return None
    ctx = expect.get("context")
    if ctx is not None and not isinstance(ctx, str):
        return None
    if len(expect["question"]) > _EXPECT_MAX or len(ctx or "") > _EXPECT_MAX:
        return None
    return _menu_key(session, {"question": expect["question"], "context": ctx or ""})


def _could_have_seen(request, session, menu, now=None, expect_key=None):
    """(ok, reason). A client that says what it rendered (`expect_key`) is checked against the
    menu on screen, of any kind. That checks CONTENT, so it cannot tell an identical re-asked
    prompt from the one the client rendered; the served record can, so when this device has ANY
    record here (a permission instance, or "other") a permission answer must match it too, exactly
    as without `expect` (`expect` adds to it, never replaces it). A client with no record at all
    (the web, which renders from /api/agents) is held to `expect` alone. Without `expect`, a permission answer needs the served record, and other menus are
    gated only by the crossover rule. Every refusal is logged with its reason; with the off switch
    present it is logged as would-refuse and allowed."""
    import time as _time
    if not isinstance(menu, dict):
        return True, None
    now = _time.time() if now is None else now
    fkey = _menu_fetch_key(request)
    with _SERVED_LOCK:
        rec = _SERVED.get((fkey, session))
    if rec is not None and (now - rec[1]) > _SERVED_TTL_S:
        rec = None
    if expect_key is not None:
        current = _menu_key(session, menu)
        if current != expect_key:
            # A chat card drawn from the structured menu rendered the agent's FULL question (_structured_menu): the
            # same menu, so its key is the overlaid one. Any other mismatch is still refused.
            sm = _structured_menu(session, menu)
            if sm is None or _menu_key(session, sm) != expect_key:
                return _refuse_or_log(session, "instance_mismatch", fkey, ("expect", expect_key), current)
        if menu.get("kind") != "permission":
            return True, None
        current = _current_instance_id(session, menu)   # also a sighting
        if rec is None or rec[0] == current:            # no record (the web): expect alone
            return True, None
        return _refuse_or_log(session, "instance_mismatch", fkey, rec, current)
    if menu.get("kind") != "permission":
        # Not gated, except a tap whose device last saw a PERMISSION prompt here: that tap was
        # meant for the permission card, and the screen has moved on to another menu.
        if rec is None or rec[0] == _SERVED_OTHER:
            return True, None
        current, reason = _SERVED_OTHER, "instance_mismatch"
    else:
        current = _current_instance_id(session, menu)
        reason = None
    if reason is not None:
        pass
    elif rec is None:
        reason = "instance_unknown"                 # this device was never shown a prompt here
    elif rec[0] != current:
        reason = "instance_mismatch"                # this device was shown a different instance
    else:
        return True, None
    return _refuse_or_log(session, reason, fkey, rec, current)


def _refuse_or_log(session, reason, fkey, rec, current):
    off = _stale_tap_check_off()
    log.warning(f"[stale-tap] {'WOULD REFUSE (check off)' if off else 'refused'} session={session} "
                f"reason={reason} device={fkey} served={rec[0] if rec else None} current={current}")
    if off:
        return True, None
    return False, reason


_COULD_NOT_HAVE_SEEN = {
    "instance_unknown": "Can't tell which prompt this is any more. Open it in Approvals.",
    "instance_mismatch": "This prompt was replaced by a newer one. Open it in Approvals to see what's waiting.",
}


def _perm_digest(session, question, context=""):
    """The permission prompt's content key: session + question + CONTEXT (the command it asks
    about). Without the context, two "Do you want to proceed?" prompts for different commands
    shared one digest, hence one card id. menu_bridge_core.menu_identity is the one rule."""
    from menu_bridge_core import menu_identity
    return hashlib.sha256((session + "|" + menu_identity(question, context)).encode()).hexdigest()[:16]


def _menu_card_key(session, capture):
    """The op_key menu_bridge files this menu's card under, so a client can tie the live menu to its card by id,
    not by question text (gm msg_a03c24a8). Keyed on the detector's own capture, as the bridge keys it. None for a
    menu kind the bridge never files (a permission prompt: its id is instance_id) and for part 2+ of a multi-part
    question, whose question is not the one its card was keyed on. A codex or other answer-in-terminal menu IS filed,
    as a card no device may answer. A key can
    still match no pending row (the bridge skipped that seat, or re-uses an answered row inside its re-card guard):
    a client links only to a PENDING card with this op_key."""
    if not isinstance(capture, dict) or not capture.get("question"):
        return None
    if capture.get("kind") == "permission" or (capture.get("part_index") or 0) > 0:
        return None
    from menu_bridge_core import menu_op_key
    return menu_op_key(session, capture["question"], capture.get("context") or "")


def _mark_instance_answered(session, question, context=""):
    """Record that the current (session,question) permission prompt was ANSWERED.
    An answer is a CONFIRMED dismissal, so we flip phase->gone IMMEDIATELY (not
    just set a flag): the next same-question prompt then bumps instance_n on its
    first present observation, with no dependence on a lucky absence poll landing
    in the <1s gap. Called from handle_agent_key on a successful digit send.
    Best-effort / fail-open — the answer path never fails on this."""
    try:
        digest = _perm_digest(session, question, context)
        import time as _time
        with _INSTANCE_LEDGER_LOCK:
            led = _load_instance_ledger()
            e = led.get(f"{session}|{digest}")
            if e is not None:
                e["answered"] = True
                e["phase"] = "gone"
                e["gone_since"] = _time.time()
                _save_instance_ledger(_PERM_INSTANCE_LEDGER, led)
    except Exception as e:  # noqa: BLE001 — never let the answer path fail on this
        print(f"[watch_gateway] mark-answered failed for {session}: {e}", file=sys.stderr)


# FAIL CLOSED (gm condition on the Claude Code 2.1.286+ dashed-frame break): a permission prompt
# whose context did not parse shows a device "Do you want to proceed?" with no command, and two
# different commands then share one identity, so a stale tap could approve the wrong one. Such a
# prompt is never answered from a device: it is flagged on every card and refused on every answer
# path, on any CLI version. It is answered in the terminal (the web terminal is a terminal).
_ANSWER_IN_TERMINAL = ("This permission prompt shows no command, so it can only be answered in the "
                       "terminal (attach to the seat, or open its web terminal).")


def _contextless_permission(menu) -> bool:
    """True for a permission prompt with no parsed context (see _ANSWER_IN_TERMINAL)."""
    return isinstance(menu, dict) and menu.get("kind") == "permission" \
        and not str(menu.get("context") or "").strip()


_ANSWER_IN_TERMINAL_CODEX = ("Codex is asking this on its own screen. Answering Codex menus from a device "
                             "is not supported yet, so answer it in the terminal (attach to the seat, or "
                             "open its web terminal).")


# A codex screen with a proven key contract (codex_menu_contract.SCREENS) is answered from its CARD, where the answer
# is checked against the live screen and verified by effect; the live-screen paths (/agent-key) stay terminal-only.
_ANSWER_ON_CARD_CODEX = ("Codex is asking this on its own screen. Answer it on its card in Approvals, or in the "
                         "terminal (attach to the seat, or open its web terminal).")
_CODEX_OPTION_IN_TERMINAL = ("This option opens a Codex screen a device cannot answer yet, so pick it in the "
                             "terminal (attach to the seat, or open its web terminal).")
_CODEX_SCREEN_MOVED = ("The Codex prompt on that seat's screen no longer matches this card, so nothing was sent. "
                       "The card stays open; answer it in the terminal if it does not update.")


def _terminal_only(menu) -> bool:
    """A menu no device may answer: a permission prompt with no command shown, or ANY codex menu
    (the detector stamps codex menus menu_family='codex' + answer_in_terminal; fail-closed until a
    codex screen has a real fixture and a proven answer contract, gm msg_325ca9bf)."""
    return _contextless_permission(menu) or (
        isinstance(menu, dict) and (menu.get("menu_family") == "codex" or menu.get("answer_in_terminal") is True))


def _terminal_only_reason(menu) -> str:
    if isinstance(menu, dict) and menu.get("menu_family") == "codex":
        return _ANSWER_ON_CARD_CODEX if menu.get("codex_screen") else _ANSWER_IN_TERMINAL_CODEX
    return _ANSWER_IN_TERMINAL


def _perm_pseudo_row(session, menu):
    """Additive read-time PERMISSION pseudo-row (D3) from a live detector
    pending_menu whose kind=='permission'. OPTION-ONLY: every option is forced
    input_kind='direct' — native permission prompts are a fixed Yes/Yes-always/No
    set with NO free-text slot (the operator field finding 2026-08-15), distinct from
    menu/questionnaire cards. Answered via /agent-key (live pane), never the
    ledger; the 'perm:' id prefix is what the /answer guard + client transport
    switch key off so it can never be routed to the ledger by accident."""
    import time as _time
    from datetime import datetime as _dt, timezone as _tz
    q = menu.get("question") or ""
    # Per-instance identity (DEC-1786771513): instance_n distinguishes consecutive
    # same-question prompts. digest is the content key; the id carries the instance
    # so distinct prompts are distinct approvals rows (no dedup-to-one collision).
    _n, _digest = _stamp_instance(session, menu)
    opt_objs = [{"n": o["n"], "label": o.get("label", ""), "input_kind": "direct"}
                for o in (menu.get("options") or [])
                if isinstance(o, dict) and o.get("n")]
    captured = menu.get("captured_at")
    created_iso = _dt.fromtimestamp(
        captured if isinstance(captured, (int, float)) else _time.time(),
        _tz.utc).isoformat()
    # DECODE-SAFE SHAPE (fix 2026-08-15): top-level `options` MUST be a list of
    # STRING labels — every other approval row is that shape, and the iOS/watch
    # clients decode the whole /pending-approvals array as [PendingApproval] where
    # options is [String]; a list-of-objects here would fail the WHOLE array decode
    # (not just this row) on any client. The structured options ride the `menu`
    # field (MenuData shape) exactly like bridged kind='menu' rows — so the client
    # reuses the same OptionRowsView path, and OLD clients still decode (they just
    # ignore the unknown kind='permission'). Additive + backward-compatible.
    row = {"id": f"perm:{session}:{_digest}:{_n}", "kind": "permission",
           "from_agent": session, "session": session, "question": q,
           "options": [o["label"] for o in opt_objs],
           "menu": {"question": q, "options": opt_objs,
                    "selected_n": menu.get("selected_n"),
                    "source_session": session, "captured_at": captured,
                    # The command the prompt is about, exactly as the detector read it: a client answering via
                    # /agent-key sends it back as expect.context, and the gateway's check digests both.
                    "context": menu.get("context") or ""},
           "selected_n": menu.get("selected_n"),
           "chrome": menu.get("chrome"), "instance_id": f"{_digest}:{_n}",
           "created_at": created_iso, "urgency": 2}
    _inst = _menu_hook_instance(session, menu)
    if _inst:
        # A NEW field. instance_id keeps its shipped meaning (the ledger's digest:n: clients key the
        # card's render identity on it, and the served record compares it); the row id is unchanged.
        row["instance"] = row["menu"]["instance"] = _inst
    if _terminal_only(menu):
        row["answer_in_terminal"] = row["menu"]["answer_in_terminal"] = True
        row["answer_in_terminal_reason"] = _terminal_only_reason(menu)
    row["priority_score"] = _priority_score(row)
    return row


#: The cold permission sweep runs one at a time; the rows of the last one serve the polls that arrive meanwhile.
_PERM_COLD_SCAN_LOCK = _threading.Lock()
_PERM_COLD_LAST: tuple = ()


def _perm_pseudo_rows():
    """Scan the live fleet for permission prompts -> additive pseudo-rows.
    BOUNDED (one detector read per session, the same seam /agents uses) and
    FAIL-OPEN: any error yields an empty permission set, so a detector hiccup can
    NEVER break the whole approvals feed (gm gate #2; mirrors the _qnr_pseudo_row
    try/except in handle_pending). Per-session errors are skipped individually so
    one bad scrape doesn't sink the rest."""
    global _PERM_COLD_LAST
    rows = []
    present_keys, scanned = set(), set()
    cold_held = False
    try:
        ast = _agent_status()
        # Fast path: if _agents_cache has data, target only sessions that flag has_pending_menu
        # instead of sequentially executing subprocesses across the entire live fleet (60+ sessions).
        cached_data = _agents_cache.get("data")
        if isinstance(cached_data, list):
            target_sessions = [r.get("tmux_session") or r.get("id") for r in cached_data if r.get("has_pending_menu")]
            # Only sessions actually read this pass may count as "prompt absent": an unflagged
            # session was not looked at, and treating it as absent bumped live prompts' instances.
            scanned = {s for s in target_sessions if s}
        else:
            # COLD (no /agents listing yet: the first minutes after a start). ONE full sweep at a time: a poll that
            # arrives while one runs gets its last answer, never a second sweep beside it (each is a fork per pane).
            if not _PERM_COLD_SCAN_LOCK.acquire(blocking=False):
                return [dict(r) for r in _PERM_COLD_LAST]     # one atomic read of a tuple the sweep rebinds whole
            cold_held = True
            target_sessions = _tmux_session_names()
            scanned = set(target_sessions)

        for sess in target_sessions:
            if not sess:
                continue
            try:
                st = ast.get_agent_status(sess)
                menu = st.get("pending_menu") if isinstance(st, dict) else None
                if isinstance(menu, dict) and menu.get("kind") == "permission":
                    row = _perm_pseudo_row(sess, menu)
                    rows.append(row)
                    # remember (session|digest) so the reap step below can mark
                    # every OTHER tracked prompt on a scanned session absent.
                    q = menu.get("question") or ""
                    present_keys.add(f"{sess}|{_perm_digest(sess, q, menu.get('context') or '')}")
            except Exception as e:  # noqa: BLE001 — one bad session never sinks the scan
                print(f"[watch_gateway] perm pseudo-row skip {sess}: {e}", file=sys.stderr)
    except Exception as e:  # noqa: BLE001 — detector hiccup never breaks the feed
        print(f"[watch_gateway] perm pseudo-row scan failed: {e}", file=sys.stderr)
        return []
    finally:
        if cold_held:
            _PERM_COLD_LAST = tuple(dict(r) for r in rows)    # rebound, never edited in place: a reader sees old or new
            _PERM_COLD_SCAN_LOCK.release()
    # ABSENCE RECONCILE: this sweep saw every live session, so a tracked prompt on
    # a scanned session that is NOT present now has cleared — observe its absence
    # so a self-cleared prompt (no /agent-key answer) still transitions present->
    # gone (flap-grace bounded) and the replacement bumps. Fail-open.
    _reap_absent_instances(present_keys, scanned)
    return rows


def _reap_absent_instances(present_keys, scanned_sessions, now=None):
    """Observe absence for tracked (session|digest) keys whose session WAS scanned
    this sweep but whose prompt is not present — the self-clear path (no answer
    signal). Only reaps keys of scanned sessions (a session we didn't scan may
    just be offline this beat; don't fabricate absence for it). Fail-open."""
    import time as _time
    try:
        now = _time.time() if now is None else now
        with _INSTANCE_LEDGER_LOCK:
            led = _load_instance_ledger()
            changed = False
            for key, e in led.items():
                sess = key.split("|", 1)[0]
                if sess not in scanned_sessions or not isinstance(e, dict):
                    continue
                digest = key.split("|", 1)[1] if "|" in key else ""
                if key in present_keys:
                    # a sighting: clears a pending absence, or opens a new instance after gone
                    _instance_step(led, sess, digest, present=True, now=now,
                                   identity=lambda s=sess: _perm_source_identity(s))
                    changed = True
                elif e.get("phase") != "gone":
                    _instance_step(led, sess, digest, present=False, now=now)
                    changed = True
            if changed:
                _save_instance_ledger(_PERM_INSTANCE_LEDGER, led)
    except Exception as e:  # noqa: BLE001 — reconcile is best-effort
        print(f"[watch_gateway] instance reap failed: {e}", file=sys.stderr)


def _client_capabilities(request):
    """The tokens of the client's X-Client-Capabilities header (comma/space list, lower-cased). An ABSENT/empty
    header => the empty set: an old client that never sends it MUST be treated as non-capable (default SAFE)."""
    try:
        cap = request.headers.get("X-Client-Capabilities", "") or ""
    except Exception:  # noqa: BLE001 — a header read failure defaults SAFE
        cap = ""
    return {t.strip().lower() for t in re.split(r"[,\s]+", cap) if t.strip()}


def _client_hydrates_multipart(request):
    """§1.1(b) condition 3: True iff the client advertises multi-part hydration via
    the X-Client-Capabilities header (token 'hydrates-multipart')."""
    return "hydrates-multipart" in _client_capabilities(request)


def _client_answers_secret_forms(request):
    """True iff the client can answer a secure form (token 'secret_form'): it draws menu.secret as masked fields and
    sends the values to POST /secret-submit. Build 382 and older send no such token and never see the card."""
    return request is not None and "secret_form" in _client_capabilities(request)


#: The spec keys a secure-form card is served with (secret_store.request writes exactly these). Rebuilt from this
#: list, so a hand-written row can never carry anything else out on the card.
SECRET_SPEC_KEYS = ("name", "kind", "fields", "purpose", "seat", "expires_at")
#: Optional spec keys, served only when well formed (absent otherwise, so a form filed before them stays valid):
#: digits (bool: true only for kind otp, the number pad) and link ({url, label}: card_link.served).
SECRET_SPEC_OPTIONAL_KEYS = ("digits", "link")


def _secret_menu(r):
    """menu for a secret_form row: {"secret": <spec>} from known keys only, or None when it has no well-formed spec.
    The apps decode the whole pending list strictly, so a hand-written row with a wrong-typed key is never served
    (one bad row would blank every card)."""
    import secret_store
    spec = secret_store.spec_of(r)
    if spec is None:
        return None
    out = {k: spec.get(k) for k in SECRET_SPEC_KEYS}
    fields = out["fields"]
    if not (all(isinstance(out[k], str) for k in ("name", "kind", "purpose", "seat", "expires_at"))
            and isinstance(fields, list) and 1 <= len(fields) <= 4 and all(isinstance(f, str) for f in fields)):
        return None
    if isinstance(spec.get("digits"), bool):           # the number pad: true only on an otp form
        out["digits"] = spec["digits"] and out["kind"] == "otp"
    import card_link
    link = card_link.served(spec.get("link"))
    if link is not None:
        out["link"] = link
    return {"secret": out}


def _card_link(r):
    """A card's top-level `link` ({url, label} or None): its evidence.link, checked again (card_link.served). A
    secure form's link is menu.secret.link instead, so it is None here."""
    import card_link
    return card_link.row_link(r)


def _card_job(r):
    """A card's (job_id, prep_done): its evidence.job_id / evidence.prep_done checked again (card_job.row_job), each
    None when absent or malformed (contract now-tray v1.6: the person-job a card belongs to, and what is done)."""
    import card_job
    return card_job.row_job(r)


def _secret_detail_echo(row):
    """A secure form opened by id (a push tap) on an app that cannot answer it: the question with nothing to press
    and no form spec, like the multi-part read-only echo (_failsafe_unhydrated_multipart)."""
    echo = dict(row)
    echo["options"] = []
    echo["menu"] = {"read_only": True, "fail_safe": True, "options": [],
                    "notice": "Secure form: enter it on the dashboard."}
    return echo


def _failsafe_unhydrated_multipart(out_row, capable):
    """§1.1(b) condition 3 — capability-gated fail-safe. `out_row` is a /pending
    output dict. If it is a multi-part menu NOT yet hydrated (walk_complete:false)
    and the client is NOT capable of hydrating it, rewrite it to a READ-ONLY echo
    (no tappable options + explicit read_only flag) so the raw un-hydratable card
    is NEVER returned as submittable — the release stays safe WITHOUT an atomic
    server/client deploy. A capable client gets the raw card and hydrates it via
    /agent-menu-capture. Non-menu / single-part / already-hydrated rows pass
    through untouched. Pure (returns a new dict on rewrite; never mutates input)."""
    menu = out_row.get("menu")
    if not isinstance(menu, dict):
        return out_row
    if not (menu.get("multipart") and not menu.get("walk_complete")):
        return out_row                                   # single-part / hydrated
    if capable:
        return out_row                                   # capable => raw, it hydrates
    echo = dict(out_row)
    m = dict(menu)
    m["read_only"] = True                                # new clients: render read-only
    m["fail_safe"] = True
    m["options"] = []                                    # nothing tappable (safe for ANY client)
    m["notice"] = "Multi-part menu — open the agent to answer."
    echo["menu"] = m
    echo["options"] = []
    return echo


def gate_menu_rows_for_client(rows, request):
    """THE SINGLE CHOKEPOINT (§1.1(b) cond3, gm scope 2026-08-26): every approval/
    menu row that egresses to a client passes through here before it is serialized.
    Reads the client capability ONCE, then applies the read-only fail-safe to each
    un-hydrated multi-part row (_failsafe_unhydrated_multipart is a per-row no-op for
    single-part / already-hydrated / capable-client rows).

    Any route that returns an approval/menu row to a client MUST serve through this
    one seam — a SECOND un-gated egress is the exact failure mode that produced the
    detail-endpoint gap (handle_pending gated the list but handle_approval_detail
    served raw; caught live on the operator's build-154, 2026-08-26). Centralizing the gate
    here means a future egress is gated by construction, not by remembering to wire
    it. Accepts a list; single-row callers pass [row] and take [0].
    """
    capable = _client_hydrates_multipart(request)
    signs_in = request is not None and "claude_auth" in _client_capabilities(request)
    connects = _client_connects(request)
    return [_connect_row(_claude_auth_row(_failsafe_unhydrated_multipart(r, capable), signs_in), connects)
            for r in rows]


def _client_connects(request):
    """True iff the client runs One-button Connect (token 'connect'): it draws menu.connect and, on a tap, calls
    POST /connect/<provider>/start and opens the launch in the system auth session. Older clients never send it."""
    return request is not None and "connect" in _client_capabilities(request)


def _connect_row(row, capable):
    """A Connect card (kind 'connect'), mirroring the secure form's gate: menu.connect (connect_card.SERVED_KEYS only,
    rebuilt from the checked spec: never the expected account or the client) and the link with kind connect for a
    client that sends the `connect` capability; for any other client a read-only notice whose one button is the
    plain ?card= start (link {url, label}, no kind), which works from a browser on the tailnet signed in as the
    owner. Nothing to tap either way: the card closes itself once connected. Other rows pass through untouched."""
    if not isinstance(row, dict) or row.get("kind") != "connect":
        return row
    import connect_card as CC
    spec = CC.spec_of(row)
    out = dict(row)
    out["options"] = []
    link = row.get("link") if isinstance(row.get("link"), dict) else None
    if capable and spec is not None:
        out["menu"] = {"connect": CC.served(spec), "options": []}
    else:
        out["menu"] = CC.read_only_menu()
        if link is not None:
            link = {"url": link.get("url"), "label": link.get("label")}
    if spec is None:
        link = None                      # a hand-written row that fails the spec check starts nothing
    if "link" in row or link is not None:
        out["link"] = link
    return out


#: The keys a sign-in card (kind 'claude_auth') is served with; rebuilt from this list, never the stored blob.
CLAUDE_AUTH_KEYS = ("phase", "state", "refresh_expires_at", "episode")


def _claude_auth_row(row, capable):
    """A sign-in card: menu.claude_auth (known keys only) and nothing to tap for a client that draws the sign-in sheet
    (X-Client-Capabilities: claude_auth); a read-only notice for any other client (a tap could not sign anyone in).
    Other rows pass through untouched."""
    if not isinstance(row, dict) or row.get("kind") != "claude_auth":
        return row
    raw = row.get("menu")
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            raw = None
    spec = (raw or {}).get("claude_auth") if isinstance(raw, dict) else None
    out = dict(row)
    out["options"] = []
    if capable and isinstance(spec, dict):
        out["menu"] = {"claude_auth": {k: spec.get(k) for k in CLAUDE_AUTH_KEYS}, "options": []}
    else:
        out["menu"] = {"read_only": True, "fail_safe": True, "options": [],
                       "notice": "Sign in to Claude again from the dashboard."}
    return out


def _options_n_str(opts):
    """Serve-boundary guard: flat feed `options[].n` -> str. The client decodes
    the WHOLE pending array strictly (MenuData.Option.n:String; one int-n row
    nils every card = surface dark-out). _menu() already coerces the menu blob;
    this closes the same class on the flat column, which reached the wire
    verbatim and was guarded by producer discipline only (approval.py coerces
    at CLI-create, but non-CLI writers can store int n). 2026-09-10 hardening,
    ob commission msg_1e8eb9f1."""
    if not isinstance(opts, list):
        return opts
    out = []
    for o in opts:
        if isinstance(o, dict) and o.get("n") is not None and not isinstance(o["n"], str):
            o = {**o, "n": str(o["n"])}
        out.append(o)
    return out


async def handle_pending(request):
    if not _authorized(request):
        return _json({"ok": False, "error": "unauthorized"}, status=401)
    # OFF THE LOOP (2026-12-01 outage, gm msg_900f4074): the rows read sqlite and, until GET /agents has a listing,
    # sweep the fleet for permission prompts (a ps fork per pane). The phone polls this every few seconds.
    import asyncio
    rows = await asyncio.get_event_loop().run_in_executor(None, _pending_rows, request)
    return _json({"ok": True, "pending": rows})


def _pending_rows(request):
    """The /pending-approvals list, as served. Shared with /attention (whose waiting cards carry these rows
    unchanged) and the attention detector. `request` None (the detector): no client capability gate and no
    served-instance bookkeeping, since no client is being served."""
    store = ApprovalStore(); store.migrate()
    # A secure form (kind 'secret_form') goes only to a client that can answer it (X-Client-Capabilities:
    # secret_form -> POST /secret-submit). Any other client, and the attention detector (request None), never gets
    # it: a card they cannot answer would only show buttons that are refused.
    secret_ok = _client_answers_secret_forms(request)
    rows = [r for r in store.pending_to_notify()
            if r.get("kind") != "secret_form" or (secret_ok and _secret_menu(r) is not None)]
    out = [{"id": r["id"], "from_agent": r["from_agent"], "question": r["question"],
            "options": _options_n_str(
                json.loads(r["options"]) if isinstance(r["options"], str) else r["options"]),
            "created_at": r["created_at"],
            "summary": r.get("summary"), "risk_level": r.get("risk_level"),
            "reversibility": r.get("reversibility"), "feature": r.get("feature"),
            "kind": r.get("kind"), "evidence": _evidence(r),
            "menu": _secret_menu(r) if r.get("kind") == "secret_form" else _menu(r),
            # §6.1 human_task feed export (additive via .get -> legacy/unarmed
            # rows emit None; old clients ignore the unknown keys). Without these
            # the client can render neither the block_task text, the blocks_what
            # subtext/deep-link, nor the snoozed state.
            "block_task": r.get("block_task"), "blocks_what": r.get("blocks_what"),
            "snoozed_until": r.get("snoozed_until"),
            # The last tap was not sent and why, in plain words (approval_resume.NOTE_NOT_SENT): the card waits
            # for the same answer again. Additive, and only on such a card: every other row is unchanged.
            **({"not_sent": r["resume_error"]} if r.get("resume_error") else {}),
            # The card's one button {url, label} (card_link), only on a card that has one: this list stays
            # byte-identical for every other row (test_attention_compat). Absent = null = no link.
            **({"link": lk} if (lk := _card_link(r)) else {}),
            # The person-job it belongs to and what is already done (card_job, contract now-tray v1.6), each only on
            # a card that has it: every other row stays byte-identical (test_attention_compat).
            **{k: v for k, v in zip(("job_id", "prep_done"), _card_job(r)) if v is not None},
            "priority_score": _priority_score(r)} for r in rows]
    # §4.1: pending questionnaires ride the SAME queue as additive pseudo-rows
    # (kind='questionnaire'). Old clients ignore the unknown kind.
    try:
        qstore = QuestionnaireStore(); qstore.migrate()
        out.extend(_qnr_pseudo_row(q) for q in qstore.list_pending())
    except Exception as e:  # noqa: BLE001 — never let questionnaires break the approvals feed
        print(f"[watch_gateway] questionnaire pseudo-row merge failed: {e}", file=sys.stderr)
    # D3: live native permission prompts ride the SAME queue as additive pseudo-
    # rows (kind='permission'), answered via /agent-key. _perm_pseudo_rows is
    # itself fail-open; this extra guard is defense-in-depth.
    try:
        out.extend(_perm_pseudo_rows())
    except Exception as e:  # noqa: BLE001 — never let the permission scan break the feed
        print(f"[watch_gateway] permission pseudo-row merge failed: {e}", file=sys.stderr)
    # §1.1(b) condition 3 — CAPABILITY-GATED FAIL-SAFE via the single chokepoint
    # (gate_menu_rows_for_client): a client that can't hydrate a multi-part card
    # (no 'hydrates-multipart' capability, incl. an ABSENT header = default SAFE)
    # NEVER receives the raw un-hydrated multi-part card as submittable — it is
    # rewritten to a read-only echo. A capable client gets it raw + hydrates via
    # /agent-menu-capture. This makes store-but-mark safe WITHOUT an atomic
    # server/client deploy. The detail endpoint serves through the SAME seam.
    if request is not None:
        out = gate_menu_rows_for_client(out, request)
    # R8 (§3.1): the queue is PRIORITY-SORTED server-side; the ONE ordering brain, since the
    # watch renders server order as-is. Ties -> NEWEST first (see _sort_queue).
    _sort_queue(out)
    for r in out:      # remember which permission instance this device is being shown
        if request is not None and r.get("kind") == "permission" and r.get("instance_id"):
            _note_served(request, r.get("session"), r["instance_id"])   # the ledger's digest:n
    return out


def _gateway_answer_tags(body):
    """R7d spoof guard for the AUTHENTICATED bearer edge (handle_answer).

    The gateway's bearer token authenticates the operator, so the principal is set
    SERVER-SIDE and a client-claimed `answered_by` in the request body is
    IGNORED (an agent must not be able to POST answered_by='operator'). `surface`
    is provenance-only, but a client on THIS (watch bearer) edge must not be
    able to forge a DIFFERENT authenticated edge, so it is constrained to
    watch|phone (the app declares which); anything else falls back to 'watch'.

    An answer from a notification's action button (the app sends via="notification" beside its watch|phone surface)
    is recorded as surface 'notification'; which device it came from stays in answer_device.

    Returns (surface, answered_by). Never trust the body for the principal —
    surface is audit-only and NEVER gates an authz decision (§ trust boundary). The one thing the notification
    marker does is NARROW what this answer may do (handle_answer refuses it on a card that must be opened): a client
    that leaves it out is the operator answering in the app, as before."""
    if (body or {}).get("via") == "notification":
        return "notification", "operator"
    surface = (body or {}).get("surface")
    if surface not in ("watch", "phone"):
        surface = "watch"
    return surface, "operator"


def _device_label(stored):
    """The label of a stored "<device_id>:<label>" answer device (attention_items._device_label)."""
    import attention_items as AI
    return AI._device_label(stored)


def _answer_device(request) -> str | None:
    """"<device_id>:<label>" for a device token, None for the fleet bearer.

    Derived from the principal the middleware resolved — NEVER from the request body, for
    exactly the reason `answered_by` is: a client that could name its own device could name
    somebody else's, and the whole value of this field is that it is not the client's word.
    None for the fleet bearer because that credential identifies no device, and inventing a
    label for it would be a fabrication that reads like evidence."""
    _, principal = _resolved_principal(request)
    principal = principal or {}
    dev_id = principal.get("id")
    if not dev_id or dev_id == "legacy":
        return None
    label = (principal.get("label") or "").strip()
    return f"{dev_id}:{label}" if label else str(dev_id)


def _is_send_pick(row, answer, option_n) -> bool:
    """True when this answer picks "Send this reply" on a card that carries a send payload (never raises)."""
    try:
        import send_approval
        return (row is not None and answer == "option" and send_approval.payload_of(row) is not None
                and send_approval.chosen_label({**row, "option_n": option_n}) == send_approval.SEND_LABEL)
    except Exception:  # noqa: BLE001
        return False


def _sign_send_tap(store, row, caller=None):
    """A person's "Send this reply" on a reply card: sign the card's send facts and spool the request for the
    sending device (send_approval.on_answer), then merge the approval (key id, signature, expiry; no text) into the
    card's evidence as send_approval, leaving every other evidence key as it is now. Anything else, or any failure, does nothing: the answer stands either way."""
    try:
        import send_approval
        if not row or send_approval.payload_of(row) is None:
            return False
        # `answered_by` is self-asserted on the CLI edge (an agent may pass "operator"), so it never authorizes a
        # send. The person check that guards permission cards decides: no agent in the caller's process chain, the
        # card's author included, and a chain that could not be read counts as an agent (review #763 r2).
        why = _gate_answer_refusal(store, row, caller)
        if why:
            print(f"[watch_gateway] send not signed for {row.get('id')}: {why}", file=sys.stderr)
            return False
        req = send_approval.on_answer(row)
        if req is None:
            print(f"[watch_gateway] send not signed for {row.get('id')}: no key, a payload the card does not show, "
                  "or already signed", file=sys.stderr)
            return False
        # Merge the one key under the store's write lock: `row` is a snapshot from answer time, and writing its
        # whole evidence back would erase a key another writer added since (review #763 r1).
        if not store.merge_evidence(row["id"], "send_approval", send_approval.approval_record(req)):
            print(f"[watch_gateway] send approval not noted on {row['id']}: evidence unreadable", file=sys.stderr)
        return True
    except Exception as e:  # noqa: BLE001 -- the answer is durable; a failed signature means no send
        print(f"[watch_gateway] send signing failed for {row.get('id') if row else None}: {type(e).__name__}",
              file=sys.stderr)
        return False


def _voice_words(surface, quote):
    """record_answer's voice kwarg: the person's own words ride with a friday_voice answer on EVERY record_answer path
    (the human_task branch included), and nowhere else."""
    return {"voice_words": quote} if quote is not None and surface == "friday_voice" else {}


def apply_answer(store, rid, answer, *, text=None, option_n=None,
                 answer_text=None, fire=True, surface=None, answered_by=None, device=None,
                 caller=None, handed_to=None, quote=None):
    """The ONE answer state machine, shared by EVERY transport (SPEC
    all-model-parity §5: validation lives in one place, consumed not
    re-implemented). `handle_answer` (the gateway /approval-answers HTTP
    handler) parses the request then delegates here; `approval.py answer`
    (which the rewritten web API shells to — the §4 single-service boundary)
    calls it directly. This is what makes "one state machine, two transports"
    literally true: the menu / option / free-text / qnr_ / perm: validation and
    the record_answer -> fire_resume ledger transition exist in exactly one
    function, so a Claude-created and a Gemini-created row resolve identically
    regardless of which surface answers them.

    A safety-gate card (permission card or grant proposal) is answered only by a person (plan Task
    7a): `caller` is what the transport knows about who is on the other end (an answer_caller.Caller,
    or a zero-arg callable returning one), merged with this process's own chain; `handed_to` is the
    agent a timeout rule handed the card to (the on-behalf path, already consumed). A refusal is
    {ok: False, status: 403, error: 'agent_cannot_answer_gate_card', why} and records nothing.

    `store` is supplied by the caller (the gateway builds the live
    ApprovalStore; the CLI/tests build a scratch one via APPROVAL_DB_PATH) —
    apply_answer NEVER self-selects the DB, preserving the single-writer service
    boundary.

    Returns a transport-neutral dict {ok, status, applied?, error?, id,
    resume_row?}. `status` is the HTTP status the gateway maps back 1:1
    (byte-equivalent to the pre-refactor inline handler). When `fire` is True
    (the CLI/web path) the resume fires synchronously; the async gateway passes
    fire=False and schedules approval_resume.fire_resume in its executor from
    `resume_row`, so it never blocks the event loop as before.
    """
    rid = str(rid or "").strip()
    answer = str(answer or "").strip()
    text = str(text).strip() if text else None
    if not rid or not answer:
        return {"ok": False, "status": 400, "error": "id and answer required", "id": rid}
    # §3.2 legacy-answer guard: questionnaire pseudo-rows answer via their own
    # endpoints (options-are-the-actions generalized to the container).
    if rid.startswith("qnr_"):
        return {"ok": False, "status": 400,
                "error": "answer via /questionnaires/:id", "id": rid}
    # §D3 transport-unambiguity guard: permission pseudo-rows are LIVE-PANE prompts
    # answered via /agent-key (send-keys the digit), NOT the ledger resume path.
    # A future dev must not be able to wire one to /answer by accident (mirrors
    # the qnr_ guard above). The 'perm:' id prefix is the discriminator.
    if rid.startswith("perm:"):
        return {"ok": False, "status": 400,
                "error": "permission prompts answer via /agent-key (live pane)",
                "id": rid}

    # §6 human_task EARLY intercept (SERVER spec): a human_task row's three verbs
    # (done|cant|snooze) never touch the generic option/menu/record_answer path.
    # done/cant record + fire the house-style resume digest; snooze stamps
    # snoozed_until (status stays 'pending', NO resume). Symmetric guard below:
    # these three verbs are human_task-ONLY — on a normal row they'd otherwise
    # fall through to record_answer as a bogus answer.
    # A voice answer is the register peer's relay of the person's words (Shaw's apr_9eb1c247 ruling; gm msg_216f2ff5):
    # it arrives only through the gateway's /register/decide route (verb decide, held by the friday device alone),
    # which shells this core from the gateway process. Any agent in the caller chain is refused, whatever it claims.
    if surface == "friday_voice":
        why = _voice_caller_refusal(caller)
        if why:
            return {"ok": False, "status": 403, "error": "friday_voice_only_from_the_register_route", "why": why,
                    "id": rid}
    _r0 = store.get(rid)
    gate_ok = False
    if _r0 is not None and _is_gate_row(_r0):
        why = _gate_answer_refusal(store, _r0, caller, handed_to)
        if why:
            return {"ok": False, "status": 403, "error": "agent_cannot_answer_gate_card", "why": why,
                    "id": rid}
        gate_ok = True
    if _r0 is not None and _r0.get("kind") == "human_task":
        if answer not in ("done", "cant", "snooze"):
            return {"ok": False, "status": 400,
                    "error": "human_task verbs are done|cant|snooze", "id": rid}
        if answer == "snooze":
            store.snooze(rid)
            return {"ok": True, "status": 200, "applied": False, "snoozed": True, "id": rid}
        applied = store.record_answer(rid, answer, text, surface=surface,
                                      answered_by=answered_by, device=device,
                                      **_voice_words(surface, quote))
        if applied and fire:
            try:
                approval_resume.fire_resume(store.get(rid), store)
            except Exception as e:  # noqa: BLE001 — answer durable even if resume hiccups
                print(f"[watch_gateway] human_task resume failed for {rid}: {e}", file=sys.stderr)
        return {"ok": True, "status": 200, "applied": applied, "id": rid}
    # A secure form takes its value only through the form (POST /api/secrets/<id>/submit -> secret_store.py), never
    # an answer: an Approve, a pick or words here would close it with nothing stored. The card's X still cancels it.
    if _r0 is not None and _r0.get("kind") == "secret_form":
        return {"ok": False, "status": 400, "error": "secret_form_needs_the_form",
                "why": "Enter it in the secure form (the dashboard, or an app that has it), or dismiss the card.",
                "id": rid}
    # A sign-in card is closed by the server once the sign-in is verified (/auth/code), never by an answer: a tap
    # would only hide the warning with nobody signed in. 423, never 409 (the web reads 409 as "already answered").
    if _r0 is not None and _r0.get("kind") == "claude_auth":
        return {"ok": False, "status": 423, "error": "Sign in to Claude from the card's Start button or the dashboard: "
                "this card closes itself once you are signed in.", "id": rid}
    # A Connect card closes itself once the provider's token is stored (secret_store.store_connected), never on a
    # tap: an Approve would only hide the card with nothing connected. 423, never 409 (409 reads "already answered").
    if _r0 is not None and _r0.get("kind") == "connect":
        return {"ok": False, "status": 423, "error": "Connect from the card's Connect button: this card closes itself "
                "once the account is connected.", "id": rid}
    if _r0 is not None and answer in ("done", "cant", "snooze"):
        return {"ok": False, "status": 400,
                "error": "done|cant|snooze are human_task-only verbs", "id": rid}

    # §1a option answers ({answer:"option", option_n, answer_text?}) validate
    # against the row's captured menu BEFORE any state changes.
    resolved_option_n = None
    # An answer-in-terminal menu card (every codex menu) shows its question and options so the person knows what the
    # seat is asking, but no device may answer it: recording the pick would close the card while the prompt still
    # waits on the seat's screen, and the resume would press no key (fail-closed). Refused before any state change;
    # the card stays waiting until the prompt leaves the screen. 423, not 409: 409 reads as "already answered".
    _card = (_menu(_r0) or {}) if _r0 is not None and _r0.get("kind") == "menu" else None
    if _card is not None and _card.get("menu_family") == "codex" and not _card.get("answer_in_terminal") \
            and _card.get("codex_screen") and _r0.get("status") == "pending":
        # A codex screen with a proven key contract: answerable by a PERSON, one allowed option, and only while
        # the live screen is still that same screen (gm msg_7c50fed1). Every refusal records nothing.
        import codex_menu_contract
        if answer != "option" or not codex_menu_contract.answerable(_card, option_n):
            return {"ok": False, "status": 423, "error": _CODEX_OPTION_IN_TERMINAL,
                    "reason": "answer_in_terminal", "id": rid}
        # handed_to=None: a timeout rule's hand-off lets an agent answer an ordinary card for a person, never this one.
        why = _gate_answer_refusal(store, _r0, caller, None)
        if why:
            return {"ok": False, "status": 403, "error": "agent_cannot_answer_gate_card", "why": why, "id": rid}
        try:
            _live = _current_menu(_card.get("source_session") or _r0.get("from_agent"))
        except Exception:  # noqa: BLE001 -- unreadable screen: send nothing
            _live = None
        if codex_menu_contract.keys_for(_live, option_n, card_menu=_card) is None:
            return {"ok": False, "status": 423, "error": _CODEX_SCREEN_MOVED, "reason": "screen_moved", "id": rid}
    elif _card is not None and _terminal_only(_card):
        return {"ok": False, "status": 423, "error": _terminal_only_reason(_card),
                "reason": "answer_in_terminal", "id": rid}
    if answer == "option":
        resolved_option_n = option_n
        at = str(answer_text).strip() if answer_text is not None else None
        row = store.get(rid)
        if resolved_option_n is None:
            # R7: option-less is a FREE-FORM answer — only valid with text, and
            # only on a menu carrying a free_text-class option (the escape it
            # rides through the three-phase resume). Resolve option_n to it.
            if not at:
                return {"ok": False, "status": 400,
                        "error": "option_n or answer_text required", "id": rid}
            if row is not None:
                if row.get("kind") != "menu":
                    return {"ok": False, "status": 400,
                            "error": "answer 'option' is only valid on menu rows",
                            "id": rid}
                resolved_option_n = _free_text_option_n(row)
                if resolved_option_n is None:
                    return {"ok": False, "status": 400,
                            "error": "this menu has no free-text option to "
                                     "answer in your own words", "id": rid}
            # unknown id (row is None): option_n stays None -> record_answer no-ops
        if row is not None and resolved_option_n is not None:
            err = _validate_option_answer(row, resolved_option_n, at)
            if err:
                return {"ok": False, "status": 400, "error": err, "id": rid}
        # unknown id falls through: record_answer no-ops -> clean applied=False
        text = at or None
    else:
        # §2: on a menu row the options ARE the actions — legacy answers
        # (approve/deny/defer, e.g. a stale notification quick-action) must
        # not bind to it.
        row = store.get(rid)
        if row is not None and row.get("kind") == "menu":
            return {"ok": False, "status": 400,
                    "error": "menu rows answer via answer=='option' only", "id": rid}

    # A write-in that is a QUESTION keeps the decision open (gm msg_bd1ba385, Shaw twice on 01-02): his words go to
    # the card's author as a question and the card stays pending with its options, so his pick lands on the same card.
    if answer == "option" and _is_card_question(row, resolved_option_n, text, answered_by, surface):
        # Only a person, by the same check as Send (r1). Refused, nothing is recorded: a question must never close the
        # card, and Send answers the same refusal with a 403 (r2).
        why = _gate_answer_refusal(store, row, caller)
        if why:
            return {"ok": False, "status": 403, "error": "agent_cannot_send", "why": why, "id": rid}
        return _route_card_question(store, row, text, surface=surface, device=device)

    # "Send this reply" on a reply card is a person's pick, checked BEFORE the answer is recorded (review #763 r3):
    # refused, the card stays waiting for the person instead of resuming its author as if Send had been chosen.
    send_pick = _is_send_pick(_r0, answer, resolved_option_n)
    if send_pick:
        # Only the operator's own edges (the gateway's bearer, the web bridge) stamp "operator": a timeout rule
        # ("rule:<id>") or an on-behalf agent picking Send would resume the author with nothing signed (r3 delta).
        why = "not_the_operator" if answered_by != "operator" else _gate_answer_refusal(store, _r0, caller)
        if why:
            return {"ok": False, "status": 403, "error": "agent_cannot_send", "why": why, "id": rid}

    # R7d: the edge's provenance tag rides through to the ONE core. surface/
    # answered_by are provenance-only (audit/forensics) — record_answer never
    # branches on them; a missing tag defaults to surface='unknown' (back-compat).
    # A voice answer (surface friday_voice) carries the person's own words: written in the same update as the answer.
    applied = store.record_answer(rid, answer, text, option_n=resolved_option_n,
                                  surface=surface, answered_by=answered_by,
                                  device=device, gate_checked=gate_ok,
                                  **_voice_words(surface, quote))  # id-bound + answer-once
    resume_row = None
    send_signed = None
    if applied:
        row = store.get(rid)
        if send_pick:
            send_signed = _sign_send_tap(store, row, caller)
        # R7b telemetry: the submit-tap (answer recorded). Best-effort, never
        # breaks the answer path — the delivery-confirmation lines are emitted
        # from approval_resume's per-lane outcomes.
        try:
            import answer_telemetry
            answer_telemetry.log_submit(row)
        except Exception as e:  # noqa: BLE001
            print(f"[watch_gateway] answer_telemetry submit failed for {rid}: {e}",
                  file=sys.stderr)
        # Completion semantics (§3.4): accept = archive (no parked agent to
        # resume — self-ack so the watchdog never nags); respond = deliver the
        # follow-up to the agent through the normal resume path.
        if (row.get("kind") == "completion") and answer in ("accept", "approve"):
            store.ack(rid)
            # G3 (DEC-1787032722): the accept must still close the loop toward
            # from_agent — held-row notify (shadow-logs unless gm's flag is on).
            # Best-effort: a notify hiccup never breaks the answer.
            try:
                g3_accept_notify(
                    row, enabled=os.environ.get("G3_ACCEPT_NOTIFY_ENABLED") == "1")
            except Exception as e:  # noqa: BLE001
                print(f"[watch_gateway] g3_accept_notify failed for {rid}: {e}",
                      file=sys.stderr)
        elif row.get("kind") == "proposal":
            # R7a §2.2: a proposal shadow row has no live pane to resume — the
            # decision drives the learning.db lifecycle (approve -> rules-insert
            # -> applied; deny -> rejected) through the ONE canonical answer,
            # then SELF-ACKS so the watchdog never nags. The handler is
            # idempotent on the answer side (status-guarded transition), so a
            # racing double-answer applies the rule exactly once. Best-effort:
            # a learning.db hiccup never breaks the durable answer.
            try:
                import proposal_shadow
                proposal_shadow.apply_proposal_decision(row, answer, text=text)
            except Exception as e:  # noqa: BLE001
                print(f"[watch_gateway] proposal decision failed for {rid}: {e}",
                      file=sys.stderr)
            store.ack(rid)
        else:
            resume_row = row
            if fire:
                try:
                    approval_resume.fire_resume(row, store)
                except Exception as e:  # noqa: BLE001 — answer is durable even if resume hiccups
                    print(f"[watch_gateway] fire_resume failed for {rid}: {e}",
                          file=sys.stderr)
    # applied=False -> unknown/already-answered id: report cleanly, not an error.
    out = {"ok": True, "status": 200, "applied": applied, "id": rid, "resume_row": resume_row}
    if send_pick and applied:
        out["send_signed"] = bool(send_signed)   # False: recorded, but no send will happen (no key, bad payload)
    return out


def _is_gate_row(row) -> bool:
    from approval_schema import is_gate_row
    return is_gate_row(row)


def _gate_owners(store, row) -> set:
    """The agents that may never answer this gate card: the card's author, the held agent (gate) or the grant's
    proposer (gate_grant). An unreadable hold or grant leaves the author, who is always one of them."""
    import answer_caller
    owners = {answer_caller.base(row.get("from_agent"))}
    try:
        import gate_cards
        from supervision_store import SupervisionStore
        b = gate_cards.bridge_of(row) or {}
        ss = SupervisionStore(db_path=getattr(store, "db_path", None))
        if b.get("kind") == "gate":
            hold = (ss.hold(b["hold_id"]) if b.get("hold_id") else None) or ss.hold_by_card(row["id"])
            owners.add(answer_caller.base((hold or {}).get("agent")))
        elif b.get("kind") == "gate_grant" and b.get("grant_id"):
            g = ss.grant(b["grant_id"]) or {}
            owners |= {answer_caller.base(g.get("proposed_by")), answer_caller.base(g.get("created_by"))}
    except Exception as e:  # noqa: BLE001 — the author alone still refuses the common case
        print(f"[watch_gateway] gate owners unreadable for {row.get('id')}: {e}", file=sys.stderr)
    owners.discard("")
    return owners


def _gate_answer_refusal(store, row, caller=None, handed_to=None):
    """Why this answer on a gate card is refused (plan Task 7a), else None. Never raises: an error is
    'caller_unknown' (fail closed)."""
    try:
        import answer_caller
        c = caller() if callable(caller) else caller
        # This process's own chain: a seat launched without ORCHESTRA_AGENT_ID is still an agent by its runtime
        # (gm msg_ffe09664 (b)); the gateway and the API are services with no runtime below them.
        me = answer_caller.with_runtime(answer_caller.self_caller())
        c = me.merged(c if isinstance(c, answer_caller.Caller) else None)
        return answer_caller.gate_refusal(_gate_owners(store, row), c, handed_to=handed_to)
    except Exception as e:  # noqa: BLE001
        print(f"[watch_gateway] gate caller check failed for {row.get('id')}: {e}", file=sys.stderr)
        return "caller_unknown"


def _voice_caller_refusal(caller=None):
    """Why a friday_voice answer is refused by who is calling, else None. Refused: any HTTP peer (the API bridge
    passes one; a voice answer never comes that way), an agent id in the chain, an agent runtime (claude, codex, ...)
    below the nearest OrchestraOS service (a seat launched without ORCHESTRA_AGENT_ID still runs under one), or a
    chain that cannot be read (fail closed). The register route runs this core from the gateway process, a service
    with no runtime below it. Never raises."""
    try:
        import answer_caller
        peer = caller() if callable(caller) else caller
        if peer is not None:
            return "http_peer"
        c = answer_caller.self_caller()
        if c.agents:
            return f"agent:{c.agents[0]}"
        if c.unknown:
            return f"caller_unknown:{c.via}"
        rt = answer_caller.runtime_above()
        if rt is None:
            return "caller_unknown:runtime_chain"
        if rt:
            return f"agent_runtime:{rt}"
        return None
    except Exception as e:  # noqa: BLE001
        print(f"[watch_gateway] voice caller check failed: {e}", file=sys.stderr)
        return "caller_unknown"


def _person_caller_refusal(caller=None):
    """Why a person-only act (reopening a voice answer) is refused by who is calling, else None. An HTTP peer the API
    bridge describes must be a person (no agent, not unknown); with no peer, this process's own chain must hold no
    agent id and no agent runtime below the nearest service (answer_caller.runtime_above). Never raises."""
    try:
        import answer_caller
        # This process's own chain ALWAYS (a --peer is the caller's own word: an agent could name any remote peer),
        # then the peer the API bridge describes, when there is one.
        c = answer_caller.self_caller()
        if c.agents:
            return f"agent:{c.agents[0]}"
        if c.unknown:
            return f"caller_unknown:{c.via}"
        rt = answer_caller.runtime_above()
        if rt is None:
            return "caller_unknown:runtime_chain"
        if rt:
            return f"agent_runtime:{rt}"
        peer = caller() if callable(caller) else caller
        if isinstance(peer, answer_caller.Caller):
            if peer.agents:
                return f"agent:{peer.agents[0]}"
            if peer.unknown:
                return f"caller_unknown:{peer.via}"
        return None
    except Exception as e:  # noqa: BLE001
        print(f"[watch_gateway] person caller check failed: {e}", file=sys.stderr)
        return "caller_unknown"


def _ledger_has_card(rid):
    """True | False for an outward-action ledger row naming this card; None when the ledger cannot be read."""
    try:
        import outward_ledger
        c = outward_ledger._conn()
        try:
            return c.execute("SELECT 1 FROM outward_actions WHERE card_id=? LIMIT 1", [rid]).fetchone() is not None
        finally:
            c.close()
    except Exception:  # noqa: BLE001 — could not tell = refuse
        return None


def voice_reopen(store, rid, why=None, *, caller=None, person_edge=False):
    """Reopen a card the register peer answered by voice (approval_schema.reopen_voice_answer), then tell its author
    to undo what it started. person_edge=True only from an edge that authenticated a person's device (the gateway
    route, behind scope approve); every other caller goes through _person_caller_refusal. 404 no card; 403 not a
    person; 423 refused (not a voice answer, a gate card, superseded, the ledger settled it, a tap landed first:
    423, not 409, which a client reads as "already answered"); 200 reopened."""
    if not person_edge:
        who = _person_caller_refusal(caller)
        if who:
            return {"ok": False, "status": 403, "error": "Only you can reopen a voice answer, from your own device.",
                    "why": who, "id": rid}
    ok, reason, before = store.reopen_voice(rid, why, ledger_has_card=_ledger_has_card)
    if not ok:
        return {"ok": False, "status": 404 if before is None and str(reason).startswith("no card") else 423,
                "error": reason, "id": rid}
    try:
        import approval_schema as _AS
        approval_resume.deliver_voice_reopened(before, " ".join(str(why or "").split())[:500]
                                               or _AS.VOICE_REOPEN_DEFAULT_WHY)
        told = True
    except Exception as e:  # noqa: BLE001 — the reopen is durable; the author notice is best effort, and said so
        print(f"[watch_gateway] voice reopen notice for {rid} failed: {e}", file=sys.stderr)
        told = False
    return {"ok": True, "status": 200, "id": rid, "reopened_from_surface": "friday_voice", "author_told": told}


def _migrated_store():
    store = ApprovalStore(); store.migrate()
    return store


async def handle_approval_reopen(request):
    """POST /approvals/{id}/reopen {why?}: the person reopens a card the register peer answered by voice (the receipt
    push's Reopen action, the card's Reopen button). Scope approve; a peer label (friday) is refused even if it
    somehow held approve: the voice relay never reopens its own answer."""
    if not _authorized(request):
        return _json({"ok": False, "error": "unauthorized"}, status=401)
    _, principal = _resolved_principal(request)
    from scripts.device_tokens import PEER_LABELS
    if principal and str(principal.get("label") or "").strip() in PEER_LABELS:
        return _json({"ok": False, "error": "A voice relay cannot reopen its own answer."}, status=403)
    # The fleet bearer is not a person's device (every agent on this host can read it): it reopens only from the
    # phone or watch app, the same person signals the send-now path trusts (_person_surface). A paired device token
    # (Mac, Quest, a per-device phone token) is a person's device.
    if (not principal or principal.get("id") == "legacy") and not _person_surface(request):
        return _json({"ok": False, "error": "Only you can reopen a voice answer, from your own device."}, status=403)
    try:
        body = await request.json() if request.can_read_body else {}
    except Exception:  # noqa: BLE001 — no body or not JSON: reopen with the default why
        body = {}
    why = body.get("why") if isinstance(body, dict) and isinstance(body.get("why"), str) else None
    rid = request.match_info["id"]
    import asyncio
    out = await asyncio.get_event_loop().run_in_executor(
        None, lambda: voice_reopen(_migrated_store(), rid, why, person_edge=True))
    status = out.pop("status")
    return _json(out, status=status)


# ---------------------------------------------------------------------------
# Sign in to Claude again from the phone (gm GO msg_1f198542; claude_auth.SignIn does the work). Admin only and
# default-deny: a paired device token that carries 'admin' itself (the fleet bearer's '*' does not count: every agent
# on this host can read it), or the API service on loopback, which has already checked install admin for the web.
# The code is never logged: the access log records the path only, and these handlers never print a body.
# ---------------------------------------------------------------------------

_SIGNIN = None


def _signin():
    global _SIGNIN
    if _SIGNIN is None:
        import claude_auth
        _SIGNIN = claude_auth.SignIn()
    return _SIGNIN


#: The API service's own entry file, from this checkout (the gateway and the API ship together).
_API_ENTRY = Path(__file__).resolve().parent.parent / "api" / "dist" / "server.js"


def _api_parent():
    """The supervisor both services run under: the gateway's own parent process."""
    return os.getppid()


def _peer_is_api(request) -> bool:
    """True when the other end of this loopback connection is THE API service: a node/python process of this user
    whose program is this checkout's api/dist/server.js (the real path, not a name that merely ends like it) and
    which runs under the same supervisor as the gateway. Defence in depth, not a boundary: every local process runs
    as this user (it could run `claude auth login` itself, or name the real file in a command line that never runs
    it); what the check adds is the parent, and only a supervisor that agents cannot add children to makes that
    hold (`orchestra up`). The boundary is the admin device token and the install-admin web session."""
    import answer_caller
    try:
        tr = request.transport
        peer = tr.get_extra_info("peername") if tr is not None else None
        sock = tr.get_extra_info("sockname") if tr is not None else None
        proc = answer_caller.PROC
        if not peer or not sock or not proc.available() or not answer_caller.is_local_address(peer[0]):
            return False
        row = next((r for r in proc.tcp_rows() if r[0] == answer_caller._norm_ip(peer[0]) and r[1] == int(peer[1])
                    and r[3] == int(sock[1])), None)
        if row is None or row[4] != proc.uid():
            return False
        pid = proc.socket_owner(row[5])
        cmd = proc.cmdline(pid) if pid is not None else None
        if not cmd or not answer_caller._script_arg(cmd, ("api/dist/server.js",)):
            return False
        script = next(t for t in cmd[1:] if not t.startswith("-"))
        if not os.path.isabs(script):
            script = os.path.join(os.readlink(f"/proc/{pid}/cwd"), script)
        if os.path.realpath(script) != str(_API_ENTRY.resolve()):
            return False
        return proc.ppid(pid) == _api_parent()
    except Exception:  # noqa: BLE001 — unreadable: not the API
        return False


def _auth_refusal(request):
    """None when this caller may run the sign-in, else the 403 response."""
    if not _authorized(request):
        return _json({"ok": False, "error": "unauthorized"}, status=401)
    _, principal = _resolved_principal(request)
    from scripts.device_tokens import PEER_LABELS
    if principal and principal.get("id") != "legacy" \
            and str(principal.get("label") or "").strip() not in PEER_LABELS \
            and "admin" in (principal.get("scopes") or []):
        return None
    if principal and principal.get("id") == "legacy" and _peer_is_api(request):
        return None
    return _json({"ok": False, "error": "This device can't do this; use an admin device.",
                  "needed_scope": "admin"}, status=403)


async def _signin_call(fn):
    import asyncio
    return await asyncio.get_event_loop().run_in_executor(None, fn)


async def handle_auth_status(request):
    """GET /auth/status: {state, refresh_expires_at, episode?, url?, expires_at?, reason?}."""
    refused = _auth_refusal(request)
    if refused is not None:
        return refused
    return _json(await _signin_call(_signin().status))


async def handle_auth_start(request):
    """POST /auth/start: runs `claude auth login` on this server -> {episode, url, expires_at}."""
    refused = _auth_refusal(request)
    if refused is not None:
        return refused
    status, body = await _signin_call(_signin().start)
    return _json(body, status=status)


async def handle_auth_code(request):
    """POST /auth/code {episode, code} -> 200 signed_in | 409 not_sent | 422 failed. On a verified sign-in the open
    sign-in card is closed by the server."""
    refused = _auth_refusal(request)
    if refused is not None:
        return refused
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = None
    if not isinstance(body, dict):
        return _json({"result": "failed", "reason": "Send the episode and the code."}, status=422)
    episode, code = body.get("episode"), body.get("code")
    body = None                                                    # noqa: F841 — the code is not kept
    status, out = await _signin_call(lambda: _signin().code(episode, code))
    code = None                                                    # noqa: F841
    if status == 200:
        try:
            import auth_watch
            closed = await _signin_call(lambda: auth_watch.close_cards(_migrated_store()))
            log.info(f"claude sign-in verified; closed sign-in cards {closed}")
        except Exception as e:  # noqa: BLE001 — the sign-in stands; the watcher closes the card next beat
            log.warning(f"claude sign-in verified; closing the card failed: {type(e).__name__}")
    else:
        log.info(f"claude sign-in code: {status} {out.get('result')}")
    return _json(out, status=status)


def _gate_card_kind(store, rid):
    """'gate' / 'gate_grant' for a safety-gate card, else None (never raises)."""
    b = _gate_bridge(store, rid)
    return b.get("kind") if b else None


def _gate_bridge(store, rid):
    """A safety-gate card's bridge dict, else None (never raises)."""
    try:
        import gate_cards
        row = store.get(rid) if isinstance(rid, str) and rid else None
        return gate_cards.bridge_of(row) if row else None
    except Exception:  # noqa: BLE001
        return None


def _gate_wide_pick(store, rid, option_n) -> bool:
    """True when this pick changes more than one agent: option 4 on a gate card (allow for all agents), or Confirm
    (option 1) on a grant proposal whose scope is fleet, role or project. Those need an admin device (plan §7.2)."""
    n = str(option_n or "").strip()
    if n not in ("1", "4"):
        return False
    try:                                       # fail closed: a card that cannot be read counts as wide
        import gate_cards
        row = store.get(rid) if isinstance(rid, str) and rid else None
        b = gate_cards.bridge_of(row) if row else None
    except Exception:  # noqa: BLE001
        return True
    if not b:
        return False
    if b.get("kind") == "gate":
        return n == "4"
    if b.get("kind") == "gate_grant" and n == "1":
        scope = b.get("scope")
        if scope is None:                      # a card filed before the bridge named its scope: read the grant
            try:
                g = _sup_store().grant(b.get("grant_id"))
                scope = (g or {}).get("scope")
            except Exception:  # noqa: BLE001 — unreadable: treat as wide (the safe side)
                scope = "fleet"
        return scope in ("fleet", "role", "project")
    return False


def _http_caller(request):
    """Who is on the other end of this request (answer_caller.of_peer). A request with no socket to look at (a
    test double) is unknown: fail closed."""
    import answer_caller
    try:
        tr = request.transport
        peer = tr.get_extra_info("peername") if tr is not None else None
        sock = tr.get_extra_info("sockname") if tr is not None else None
    except Exception:  # noqa: BLE001
        peer = sock = None
    if not peer or not sock:
        return answer_caller.Caller((), True, "no_peer")
    return answer_caller.of_peer(peer[0], peer[1], sock[1],
                                 forwarded_peer=request.headers.get(answer_caller.PEER_HEADER),
                                 forwarded_for=request.headers.get("X-Forwarded-For"))


# ---------------------------------------------------------------------------
# POST /secret-submit: a secure form's values, typed in the app (gm GO msg_83030f1d, plan msg_0865ed22).
#
# The values go to scripts/secret_store.py over STDIN, the same store (and the same checks: the card is a pending,
# unexpired secret_form, exactly its fields, 1..16 KB each) behind the dashboard's POST /api/secrets/<id>/submit. Not
# a proxy to that route: its gate needs an install admin, which a loopback call from here is not, and vouching for
# the gateway there would be a new trust path into the API.
#
# A value must never reach a log, a response or an error: the body is read raw (64 KB cap), parsed in a try, and
# every failure is a fixed code. The one log line names the card, the field names (only when well formed), the byte
# counts and the device. Only an OPERATOR device may submit: the fleet bearer (the operator's phone and iPad) or a
# device holding owner or admin. A service token with approve answers cards, never types a secret for the operator.
# ---------------------------------------------------------------------------

SECRET_STORE_SCRIPT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "secret_store.py")
#: Above the store's own worst case (two 30 s sqlite waits + its 10 s lock wait), like the API's 75 s.
SECRET_STORE_TIMEOUT_S = 75.0
SECRET_SUBMIT_MAX_BYTES = 64 * 1024
_SECRET_CARD_RE = re.compile(r"^apr_[A-Za-z0-9_]{1,64}$")
_SECRET_FIELD_RE = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
_SECRET_MAX_FIELDS = 4
_SECRET_STATUSES = (200, 400, 403, 404, 409, 410, 500)
_OPERATOR_SCOPES = ("*", "owner", "admin")


def _is_operator_device(request) -> bool:
    """THE rule for acting as the operator with a secret: POST /secret-submit (typing a value) and POST
    /connect/<provider>/start (starting a sign-in that stores a token) both take it, and only it: the fleet bearer or
    a device holding owner or admin. A service token holding `approve` is refused by both."""
    _, principal = _resolved_principal(request)
    scopes = (principal or {}).get("scopes") or ()
    return any(s in scopes for s in _OPERATOR_SCOPES)


def _utf8_ok(v: str) -> bool:
    """False for a lone surrogate ("\\ud800" in the JSON): encoding it later would raise with the character in the
    exception text, which aiohttp logs."""
    try:
        v.encode("utf-8")
        return True
    except UnicodeEncodeError:
        return False


def _parse_secret_submit(raw: bytes):
    """(card_id, fields, surface, chat_seat) or a refusal code. Shape only: the store checks the values against the card.
    chat_seat is passed on raw (a str or None): the notice job checks it, so nothing here can fail on it."""
    try:
        body = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        return "bad_body"
    if not isinstance(body, dict):
        return "bad_body"
    fields = body.get("fields")
    if not isinstance(fields, dict) or not (1 <= len(fields) <= _SECRET_MAX_FIELDS) \
            or not all(isinstance(n, str) and _SECRET_FIELD_RE.match(n) for n in fields) \
            or not all(isinstance(v, str) and v and _utf8_ok(v) for v in fields.values()):
        return "bad_fields"
    card = body.get("card_id")
    if not isinstance(card, str) or not _SECRET_CARD_RE.match(card):
        return "bad_card"
    surface = body.get("surface") if body.get("surface") in ("phone", "watch") else "phone"
    chat = body.get("chat_seat")
    return card, fields, surface, chat if isinstance(chat, str) else None


def _secret_store_argv(card_id, by, surface, device):
    """The store's argv: never a value. `device` is "<id>:<label>"; a label the store would refuse (a curly
    apostrophe, an emoji) falls back to the device id alone, so the provenance keeps the device."""
    import secret_store
    argv = [sys.executable, SECRET_STORE_SCRIPT, "submit", "--surface", surface]
    for d in (device, (device or "").split(":", 1)[0]):
        if d and secret_store.DEVICE_RE.match(d):
            argv += ["--device", d]
            break
    return argv + ["--card", card_id, "--by", by]


def _run_secret_store(argv, payload: bytes, timeout_s: float):
    """Run the store with `payload` on stdin; (status, verdict) from its first stdout line, or (500, store_failed).
    The store prints its verdict BEFORE it resumes the seat, so the answer goes back on that line and the child is
    left to finish the resume (its own session: a gateway restart does not cut it short), reaped by a thread."""
    import select
    import subprocess
    import threading
    import time as _t
    failed = (500, {"error": "store_failed"})
    try:
        # UTF-8 on the pipe whatever the install's locale: the store reads text stdin, and a Latin-1 locale would
        # store a non-ASCII value garbled with no error.
        child = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                 start_new_session=True, env={**os.environ, "PYTHONIOENCODING": "utf-8"})
    except OSError:
        return failed

    def _reap():
        try:
            child.wait()
        finally:
            child.stdout.close()
    try:
        try:
            child.stdin.write(payload)
            child.stdin.close()
        except OSError:
            pass                        # it exited before reading: its verdict (or none) decides
        fd, buf, deadline = child.stdout.fileno(), b"", _t.monotonic() + timeout_s
        poller = select.poll()          # not select.select: that refuses an fd >= 1024 on a busy gateway
        poller.register(fd, select.POLLIN | select.POLLHUP | select.POLLERR)
        while b"\n" not in buf:
            left = deadline - _t.monotonic()
            if left <= 0:
                child.terminate()
                return failed
            if not poller.poll(left * 1000):
                continue
            chunk = os.read(fd, 65536)
            if not chunk:
                return failed           # exited with no verdict line (crashed, killed)
            buf += chunk
            if len(buf) > SECRET_SUBMIT_MAX_BYTES:
                return failed
        try:
            verdict = json.loads(buf.split(b"\n", 1)[0].decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return failed
        if not isinstance(verdict, dict):
            return failed
        status = verdict.get("status")
        return (status if status in _SECRET_STATUSES else 500), verdict
    finally:
        threading.Thread(target=_reap, daemon=True).start()


def _secret_public_body(card_id, status, verdict):
    """What the app gets back: the dashboard API's public answer, never anything the store should not echo."""
    if status == 200:
        return {"status": "stored", "id": card_id, "name": verdict.get("name"), "stored": verdict.get("stored"),
                "bytes": verdict.get("bytes")}
    err = verdict.get("error")
    out = {"error": err if isinstance(err, str) else "store_failed", "id": card_id}
    if isinstance(verdict.get("detail"), str) and status != 500:
        out["detail"] = verdict["detail"]
    return out


async def _read_body_capped(request, cap):
    """The raw body, or None when it is over `cap` bytes. Never through request.json(): no parser error text."""
    if (request.content_length or 0) > cap:
        return None
    buf = bytearray()
    while True:
        chunk = await request.content.read(cap + 1 - len(buf))
        if not chunk:
            return bytes(buf)
        buf += chunk
        if len(buf) > cap:
            return None


# A resolved card also tells the chat it was answered from, and any seat that showed its id in its own chat in the
# last day (gm ROUTE msg_3d3b0243; scripts/card_chat_notice.py). Never the value. Off the request path and off the
# shared executor: ONE worker of its own, so a burst of answers queues notices behind each other, never the answers'
# own store runs and resumes. Scheduling can never fail an answer: every step is inside a try.
CARD_NOTICE_MAX_QUEUED = 50
#: Off under pytest unless a test turns it on (like the usage poll): a job outliving its test would read the host's
#: tmux, registry and transcripts after the test's stand-ins are gone.
CARD_NOTICE_UNDER_PYTEST = False
_card_notice = {"pool": None, "futures": set()}
_card_notice_lock = _threading.Lock()


_HUMAN_TASK_LABELS = {"done": "Done", "cant": "Can't"}


def _card_answer_label(row, answer, option_n=None, text=False):
    """(label, written, note) for an answered card's notice. A label only when the pick is one of the card's own
    buttons: a menu option by its n (answer "option"), a human task's Done/Can't, or one of the card's option
    labels. Free text is never shown: an answer in the person's own words is only "written", and words riding on
    a button are only "a written note"."""
    menu = _menu(row) or {}
    if answer == "option":
        n = None if option_n is None else str(option_n)
        if n is None or n == str(_free_text_option_n(row)):
            return None, True, False
        for o in menu.get("options") or []:
            if isinstance(o, dict) and str(o.get("n")) == n and isinstance(o.get("label"), str):
                return o["label"], False, bool(text)
        return None, True, False
    if row.get("kind") == "human_task" and answer in _HUMAN_TASK_LABELS:
        return _HUMAN_TASK_LABELS[answer], False, bool(text)
    opts = row.get("options")
    try:
        opts = json.loads(opts) if isinstance(opts, str) else (opts or [])
    except ValueError:
        opts = []
    labels = [o.get("label") if isinstance(o, dict) else o for o in (opts if isinstance(opts, list) else [])
              if isinstance(o, (str, dict))]
    if answer in labels:
        return answer, False, bool(text)
    return None, True, False


def _claude_projects_dir():
    from scripts import agent_model as AM
    return AM.claude_settings_path().parent / "projects"


def _lineage_session_ids(since_epoch):
    """root -> the session ids of its generations live inside the window (not retired, or retired since), from
    the identity DB. {} when it cannot be read: the current transcript still counts."""
    import sqlite3
    from datetime import datetime as _dt, timezone as _tz
    cut = _dt.fromtimestamp(since_epoch, _tz.utc)
    out = {}

    def _aware(v):
        d = _dt.fromisoformat(str(v).replace("Z", "+00:00"))
        return d if d.tzinfo else d.replace(tzinfo=_tz.utc)     # an older writer's naive stamp is UTC
    try:
        conn = sqlite3.connect(f"file:{ORCH_DIR / 'state' / 'orchestra-registry.db'}?mode=ro", uri=True, timeout=2)
        try:
            rows = conn.execute("SELECT root, session_id, retired_at FROM generations WHERE session_id IS NOT NULL")
            for root, sid, retired in rows:
                if retired:
                    try:
                        if _aware(retired) < cut:
                            continue
                    except (ValueError, TypeError):
                        continue
                out.setdefault(root, []).append(sid)
        finally:
            conn.close()
    except Exception:  # noqa: BLE001 — no lineage: the panes and the registry still name the current transcript
        return {}
    return out


def _card_notice_transcripts(window_s):
    """find_transcripts(session, agent, meta) for card_chat_notice: the seat's current Claude transcript plus every
    transcript of its lineage written inside the window. One directory walk per job, not one per seat."""
    import time as _t
    import away as AW
    since = _t.time() - window_s
    recent = {}
    try:
        for p in _claude_projects_dir().glob("*/*.jsonl"):
            try:
                if p.stat().st_mtime >= since:
                    recent[p.stem] = p
            except OSError:
                continue
    except OSError:
        pass
    lineage = _lineage_session_ids(since)

    def find(session, agent, meta):
        # Each id is looked up in the one walk above: no per-seat glob (that walk over every project directory
        # cost ~0.17 s a seat on the live box).
        # The DB's lineage, the panes' ids and the registry's: a /clear or a lagging attribution leaves the live
        # transcript in only one of them (fenced r3).
        sids = list(lineage.get(AW.seat_root(agent)) or ())
        for sid in list(_seat_session_ids(session, meta)) + [(meta or {}).get("session_id")]:
            if isinstance(sid, str) and sid not in sids:
                sids.append(sid)
        paths = []
        for sid in sids:
            p = recent.get(sid)
            if p is not None and p not in paths:
                paths.append(p)
        return paths
    return find


def _card_chat_notice_job(card_id, chat, *, name=None, answer=None, option_n=None, text=False, author=None):
    """`answer`/`option_n`/`text` are what /approval-answers got (see _card_answer_label). `author` None = read
    from the approvals db (a questionnaire passes its own)."""
    try:
        import card_chat_notice as CN
        chat = CN.chat_seat({"chat_seat": chat})
        written = note = False
        if author is None or answer is not None:
            row = dict(ApprovalStore().get(card_id) or {})
            if author is None:
                author = row.get("from_agent") or ""
            if answer is not None:
                answer, written, note = _card_answer_label(row, answer, option_n, text)
        reg = _load_json(ORCH_DIR / "registry.json") or {}
        metas = _resolve_sess_meta(reg.get("agents", {}) if isinstance(reg, dict) else {})

        def send(to_agent, subject, body):
            _held_store().send(from_agent="watch-gateway", to_agent=to_agent, type="notice", subject=subject,
                               body=body, priority="high", source="card_chat_notice")
        try:
            find = _card_notice_transcripts(CN.SURFACED_WINDOW_S)
        except Exception as e:  # noqa: BLE001 — costs the transcript scan only; the chat seat is still told
            log.info(f"[card-chat-notice] card={card_id} no transcript scan: {type(e).__name__}")
            find = lambda session, agent, meta: []  # noqa: E731
        import time as _t
        t0 = _t.monotonic()
        sent = CN.notify(card_id, author, chat, metas, find, send,
                         name=name, answer=answer, written=written, note=note,
                         live_sessions=set(_tmux_session_names()) or None)
        log.info(f"[card-chat-notice] card={card_id} chat={chat or '-'} sent="
                 f"{','.join(f'{a}:{int(ok)}' for a, ok in sent) or '-'} scan_s={_t.monotonic() - t0:.2f}")
        return sent
    except Exception as e:  # noqa: BLE001 — the answer stands whatever happens here; the type only, never a value
        log.info(f"[card-chat-notice] card={card_id} failed: {type(e).__name__}")
        return None


def _schedule_card_chat_notice(card_id, chat, **kw):
    """Queue the notice job on its own one-worker pool. Never raises; None when it was not queued."""
    if os.environ.get("PYTEST_CURRENT_TEST") and not CARD_NOTICE_UNDER_PYTEST:
        return None
    try:
        from concurrent.futures import ThreadPoolExecutor
        with _card_notice_lock:
            futs = _card_notice["futures"]
            if len(futs) >= CARD_NOTICE_MAX_QUEUED:
                log.info(f"[card-chat-notice] card={card_id} dropped: {len(futs)} queued")
                return None
            if _card_notice["pool"] is None:
                _card_notice["pool"] = ThreadPoolExecutor(max_workers=1, thread_name_prefix="card-notice")
            fut = _card_notice["pool"].submit(_card_chat_notice_job, card_id, chat, **kw)
            futs.add(fut)

        def _done(f):
            with _card_notice_lock:
                futs.discard(f)
        fut.add_done_callback(_done)
        return fut
    except Exception as e:  # noqa: BLE001 — never fails the answer it follows
        log.info(f"[card-chat-notice] card={card_id} not queued: {type(e).__name__}")
        return None


def _card_notice_wait(timeout=30.0):
    """Tests: wait for every queued notice job."""
    from concurrent.futures import wait
    with _card_notice_lock:
        futs = list(_card_notice["futures"])
    wait(futs, timeout=timeout)


async def handle_secret_submit(request):
    import asyncio
    from datetime import datetime as _dt, timezone as _tz
    _, principal = _resolved_principal(request)
    by = f"device:{(principal or {}).get('id') or '?'}"

    def line(card, fields, nbytes, result):
        log.info(f"[secret-submit {_dt.now(_tz.utc).isoformat()}] card={card} fields={fields} bytes={nbytes} "
                 f"by={by} result={result}")
    if not _authorized(request):
        line("?", "-", "-", "unauthenticated")
        return _json({"error": "unauthenticated"}, status=401)
    if not _is_operator_device(request):
        line("?", "-", "-", "not_admin")        # refused before the body is read
        return _json({"error": "not_admin"}, status=403)
    try:
        raw = await _read_body_capped(request, SECRET_SUBMIT_MAX_BYTES)
    except Exception:  # noqa: BLE001 — a cut or malformed transfer: a fixed code, never the parser's text
        line("?", "?", "-", "bad_body")
        return _json({"error": "bad_body"}, status=400)
    if raw is None:
        line("?", "?", "-", "too_big")
        return _json({"error": "too_big"}, status=413)
    parsed = _parse_secret_submit(raw)
    if isinstance(parsed, str):
        line("?", "?", "-", parsed)
        return _json({"error": parsed}, status=400)
    card_id, fields, surface, chat = parsed
    names = list(fields)
    nbytes = ",".join(str(len(fields[n].encode("utf-8"))) for n in names)
    argv = _secret_store_argv(card_id, by, surface, _answer_device(request))
    payload = json.dumps({"fields": fields}, ensure_ascii=False).encode("utf-8")   # not 6x \u escapes
    try:
        status, verdict = await asyncio.get_event_loop().run_in_executor(
            None, _run_secret_store, argv, payload, SECRET_STORE_TIMEOUT_S)
    except Exception:  # noqa: BLE001 — never echo an exception text: it could quote input
        status, verdict = 500, {"error": "store_failed"}
    line(card_id, ",".join(names), nbytes, "stored" if status == 200 else str(verdict.get("error") or "store_failed"))
    if status == 200:
        _schedule_card_chat_notice(card_id, chat, name=verdict.get("name") if isinstance(verdict.get("name"), str)
                                   else None)
    return _json(_secret_public_body(card_id, status, verdict), status=status)


# ---------------------------------------------------------------------------
# One-button Connect (contract/notes/connect.md; the logic is scripts/connect_flow.py, the episodes
# scripts/connect_store.py). These handlers only check the transport, run the flow off the loop and shape the
# response. Every /connect/* route refuses a request that came through Tailscale Funnel (the callback is
# tailnet-only). No code, state, token, verifier or nonce reaches a log line: the one line per request names the
# route, the provider and the result code. The access log's copy of the query string is redacted (below).
# ---------------------------------------------------------------------------

CONNECT_BODY_MAX_BYTES = 4096
_CONNECT_LOOPBACK = ("127.0.0.1", "::1", "::ffff:127.0.0.1")
#: The two unauthenticated routes (GET start, the callback) each answer at most this many requests per minute per
#: tailnet login, in this process, before any store work: a real sign-in makes one of each. Over it: a 429 page,
#: nothing read. The bucket is keyed by the Tailscale-User-Login that Serve sets (a client's own copy is dropped),
#: so one peer hammering a route cannot lock the owner out; requests without a login (tagged devices) share one
#: bucket. The header is trusted only from loopback (as _connect_owner does); a direct caller, possible when the
#: gateway host is set off loopback, is keyed by its address and cannot claim a login. At most CONNECT_RATE_KEYS buckets are kept (the stalest goes first), so memory stays bounded.
CONNECT_RATE_PER_MIN = 60
CONNECT_RATE_KEYS = 256
_connect_rate: dict = {}


def _connect_rate_ok(route: str, request=None) -> bool:
    import time as _t
    from collections import deque
    now = _t.monotonic()
    who = ""
    if request is not None:
        remote = str(getattr(request, "remote", "") or "")
        if remote in _CONNECT_LOOPBACK:                    # through Serve: the login header is Serve's, not the client's
            who = "login:" + (request.headers.get("Tailscale-User-Login") or "").strip().lower()[:256]
        else:                                              # a direct caller (host set off loopback): its address only
            who = "addr:" + remote[:64]
    key = (route, who)
    q = _connect_rate.get(key)
    if q is None:
        if len(_connect_rate) >= CONNECT_RATE_KEYS:
            stalest = min(_connect_rate, key=lambda k: _connect_rate[k][-1] if _connect_rate[k] else 0.0)
            _connect_rate.pop(stalest, None)
        q = _connect_rate[key] = deque()
    while q and now - q[0] > 60:
        q.popleft()
    if len(q) >= CONNECT_RATE_PER_MIN:
        return False
    q.append(now)
    return True


def _connect_funnel(request) -> bool:
    return bool(request.headers.get("Tailscale-Funnel-Request"))


def _connect_log(route, provider, result):
    log.info(f"[connect] {route} provider={provider} result={result}")


def _connect_response(out):
    """aiohttp response for a connect_flow.Outcome: no-store, no referrer, and for a page a CSP with no source but
    its own inline style and (only when it posts to the dashboard) one nonce'd script."""
    from aiohttp import web
    import connect_store as CS
    if out.kind == "json":
        resp = web.json_response(out.body, status=out.status)
    elif out.kind == "redirect":
        resp = web.Response(status=out.status)
        resp.headers["Location"] = out.location
    else:
        resp = web.Response(status=out.status, text=out.html or "", content_type="text/html", charset="utf-8")
        resp.headers["Content-Security-Policy"] = (
            "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'; "
            "frame-ancestors 'none'" + (f"; script-src 'nonce-{out.csp_nonce}'" if out.csp_nonce else ""))
    resp.headers["Cache-Control"] = "no-store"
    resp.headers["Referrer-Policy"] = "no-referrer"
    resp.headers["X-Content-Type-Options"] = "nosniff"
    if out.cookie:
        resp.set_cookie(CS.COOKIE_NAME, out.cookie, max_age=CS.EPISODE_TTL_S, path="/", secure=True,
                        httponly=True, samesite="Lax")
    elif out.clear_cookie:
        resp.del_cookie(CS.COOKIE_NAME, path="/", secure=True, httponly=True, samesite="Lax")
    return resp


def _connect_owner(request):
    """The owner's Tailscale login for the ?card= start, or None. Only a request that came through Tailscale Serve
    counts: it arrives from loopback, and Serve sets Tailscale-User-Login (and drops a copy the client sent)."""
    import connect_flow as CF
    if str(getattr(request, "remote", "") or "") not in _CONNECT_LOOPBACK:
        return None
    login = (request.headers.get("Tailscale-User-Login") or "").strip().lower()
    return login if login and login in CF.owner_logins() else None


async def handle_connect_start_post(request):
    import asyncio
    import connect_flow as CF
    provider = request.match_info.get("provider", "")
    if _connect_funnel(request):
        _connect_log("start", provider, "funnel")
        return _json({"ok": False, "error": "not found"}, status=404)
    if not _authorized(request):
        return _json({"ok": False, "error": "unauthorized"}, status=401)
    if not _is_operator_device(request):           # the /secret-submit rule, before the body is read
        _connect_log("start", provider, "not_admin")
        return _json({"ok": False, "error": "not_admin"}, status=403)
    try:
        raw = await _read_body_capped(request, CONNECT_BODY_MAX_BYTES)
        body = json.loads((raw or b"").decode("utf-8")) if raw is not None else None
    except Exception:  # noqa: BLE001 — a fixed code, never the parser's text
        body = None
    if not isinstance(body, dict):
        return _json({"ok": False, "error": "bad_body"}, status=400)
    client = body.get("client") if body.get("client") in ("app", "web") else "app"
    _, principal = _resolved_principal(request)
    device = _answer_device(request) or str((principal or {}).get("id") or "?")
    out = await asyncio.get_event_loop().run_in_executor(
        None, lambda: CF.start(body.get("card"), provider, device, client))
    _connect_log("start", provider, out.body.get("error") or "minted")
    return _connect_response(out)


async def handle_connect_start_get(request):
    import asyncio
    import connect_flow as CF
    provider = request.match_info.get("provider", "")
    if _connect_funnel(request):
        _connect_log("launch", provider, "funnel")
        return _connect_response(CF.page(404, "Not found", "Connect is not served here."))
    if not _connect_rate_ok("start", request):
        _connect_log("launch", provider, "rate_limited")
        return _connect_response(CF.page(429, "Connect did not start", "Too many tries: wait a minute."))
    t, card = request.query.get("t"), request.query.get("card")
    if (t is None) == (card is None):
        _connect_log("launch", provider, "bad_request")
        return _connect_response(CF.page(400, "Connect did not start", "Open Connect from its card."))
    if t is not None:
        out = await asyncio.get_event_loop().run_in_executor(None, CF.launch, t, provider)
        _connect_log("launch", provider, out.status)
        return _connect_response(out)
    owner = _connect_owner(request)
    if owner is None:
        _connect_log("card-start", provider, "not_owner")
        return _connect_response(CF.page(403, "Connect did not start",
                                         "Open this link on a device on your tailnet, signed in as the owner."))
    out = await asyncio.get_event_loop().run_in_executor(
        None, lambda: CF.start_by_card(card, provider, "tailnet:owner"))
    _connect_log("card-start", provider, out.status)
    return _connect_response(out)


async def handle_connect_callback(request):
    import asyncio
    import connect_flow as CF
    import connect_store as CS
    provider = request.match_info.get("provider", "")
    if _connect_funnel(request):
        _connect_log("callback", provider, "funnel")
        return _connect_response(CF.page(404, "Not found", "Connect is not served here."))
    if not _connect_rate_ok("callback", request):
        _connect_log("callback", provider, "rate_limited")
        return _connect_response(CF.page(429, "Connect did not finish", "Too many tries: wait a minute."))
    query = {k: request.query.get(k) for k in ("code", "state", "error")}
    cookie = request.cookies.get(CS.COOKIE_NAME)
    out = await asyncio.get_event_loop().run_in_executor(None, CF.callback, provider, query, cookie)
    _connect_log("callback", provider, out.status)
    return _connect_response(out)


async def handle_connect_episode(request):
    import asyncio
    import connect_flow as CF
    if _connect_funnel(request):
        return _json({"ok": False, "error": "not found"}, status=404)
    if not _authorized(request):
        return _json({"ok": False, "error": "unauthorized"}, status=401)
    out = await asyncio.get_event_loop().run_in_executor(None, CF.status, request.match_info.get("id", ""))
    return _connect_response(out)


class _ConnectQueryRedactor(logging.Filter):
    """The access log prints each request line. On /connect/ it would carry a launch token, a state or a code, so
    everything after the '?' of a /connect/ path is replaced before the record is emitted."""
    _RE = re.compile(r"(/connect/[^\s?\"]*)\?[^\s\"]*")

    def filter(self, record):
        try:
            msg = record.getMessage()
            if "/connect/" in msg:
                record.msg, record.args = self._RE.sub(r"\1?[redacted]", msg), ()
            fl = getattr(record, "first_request_line", None)
            if isinstance(fl, str) and "/connect/" in fl:
                record.first_request_line = self._RE.sub(r"\1?[redacted]", fl)
        except Exception:  # noqa: BLE001 — a filter never drops a record
            pass
        return True


def _install_connect_log_redaction():
    lg = logging.getLogger("aiohttp.access")
    if not any(isinstance(f, _ConnectQueryRedactor) for f in lg.filters):
        lg.addFilter(_ConnectQueryRedactor())


async def handle_answer(request):
    if not _authorized(request):
        return _json({"ok": False, "error": "unauthorized"}, status=401)
    try:
        data = await request.json()
    except Exception:
        return _json({"ok": False, "error": "bad json"}, status=400)

    store = ApprovalStore(); store.migrate()
    # "Always for all agents" (option 4) on a safety-gate card, or Confirm on a fleet / role / project grant
    # proposal, widens what many agents may do: admin or '*' only (plan §7.2). Anything else is refused before the
    # answer lands; the card stays waiting.
    if _gate_wide_pick(store, data.get("id"), data.get("option_n")) and not _sup_is_admin(request):
        return _json({"ok": False, "error": "all_agents_needs_admin"}, status=403)
    # R7d: this is the authenticated bearer edge — derive the provenance tags
    # SERVER-SIDE (principal='operator' from the bearer, surface=watch|phone as the
    # app declares). A client-claimed answered_by is ignored (spoof guard).
    surface, answered_by = _gateway_answer_tags(data)
    if surface == "notification":
        # A banner button may answer only a card that would get buttons NOW (apns_sender.card_category, read at answer
        # time): a card that runs an outward action, a gate, a screen mirror... must be opened and read. Judged here as
        # well as at push time, because a card's action can be attached just after its push went out (review #767).
        _row = store.get(data.get("id") or "")
        try:
            import apns_sender
            _cat = apns_sender.banner_category(_row)[0] if _row is not None else apns_sender.CATEGORY_OPEN
        except Exception:  # noqa: BLE001 -- not certain: the card is opened instead
            _cat = "card.open"
        if _cat == "card.open":
            return _json({"ok": False, "error": "open_the_card", "id": data.get("id")}, status=403)
    # Delegate the validation + transition to the ONE shared core; fire=False so
    # the resume runs in the executor below (the menu free-text resume sleeps
    # between phases — must not block the event loop, byte-equivalent to before).
    result = apply_answer(store, data.get("id", ""), data.get("answer", ""),
                          text=data.get("text"), option_n=data.get("option_n"),
                          answer_text=data.get("answer_text"), fire=False,
                          surface=surface, answered_by=answered_by,
                          device=_answer_device(request), caller=lambda: _http_caller(request))
    if not result["ok"]:
        body = {"ok": False, "error": result["error"]}
        for k in ("why", "reason"):
            if result.get(k):
                body[k] = result[k]
        return _json(body, status=result["status"])
    if surface == "notification" and not result["applied"] and not result.get("snoozed") and not result.get("asked"):
        # A notification button answering a card that is no longer waiting: 409 (the apps read it as "already
        # handled"). Every other client keeps 200 {applied: false}.
        return _json({"ok": False, "error": "already_answered", "id": result["id"]}, status=409)
    resume_row = result.get("resume_row")
    if resume_row is not None:
        try:
            import asyncio
            await asyncio.get_event_loop().run_in_executor(
                None, approval_resume.fire_resume, resume_row, store)
        except Exception as e:  # noqa: BLE001 — answer is durable even if resume hiccups
            print(f"[watch_gateway] fire_resume failed for {result['id']}: {e}", file=sys.stderr)
    if result["applied"] and not result.get("snoozed"):
        _schedule_card_chat_notice(result["id"], data.get("chat_seat") if isinstance(data, dict) else None,
                                   answer=str(data.get("answer") or "").strip(), option_n=data.get("option_n"),
                                   # what apply_answer records: answer_text on a pick, text on any other answer
                                   text=bool(data.get("answer_text") if data.get("answer") == "option"
                                             else data.get("text")))
    return _json({"ok": True, "applied": result["applied"], "id": result["id"],
                  "snoozed": result.get("snoozed"),
                  **({"asked": True, "sent_to": result.get("sent_to")} if result.get("asked") else {})})


def _safe_retired(entry, row):
    """A RETIRED card (author/gm: no longer needed; operator ruling 2026-10-10) goes to clients with
    the real status 'retired' + a 'retired' object {by, reason, superseded_by, at} (gm msg_6003469a:
    all three clients confirmed an unknown status is safe). ONE place, so /history and
    /approvals/{id} cannot disagree. Every other row is untouched."""
    if row.get("status") == "retired":
        from approval_schema import export_retired
        x = export_retired(dict(row))
        entry["status"], entry["retired"] = x["status"], x["retired"]
        entry["answered_at"] = entry.get("answered_at") or x["retired"]["at"]
    return entry


async def handle_history(request):
    """Answered decisions, newest-first (for the iOS history surface). Additive,
    read-only; leaves the pending/answer/resume flow untouched. Optional ?limit=
    (default 50, capped 200)."""
    if not _authorized(request):
        return _json({"ok": False, "error": "unauthorized"}, status=401)
    try:
        limit = max(1, min(200, int(request.query.get("limit", 50))))
    except (TypeError, ValueError):
        limit = 50
    store = ApprovalStore(); store.migrate()
    rows = store.history(limit)
    out = [{"id": r["id"], "from_agent": r["from_agent"], "question": r["question"],
            # A menu card whose question was filled from the agent's log (menu_bridge._fill_full_question): the slice
            # the pane showed, which is what a live menu carries. None otherwise. Additive.
            "question_visible": (_menu(r) or {}).get("question_visible"),
            "options": json.loads(r["options"]) if isinstance(r["options"], str) else r["options"],
            "created_at": r["created_at"], "answered_at": r.get("answered_at"),
            "answer": r.get("answer"), "answer_text": r.get("answer_text"),
            "status": r.get("status"),
            "summary": r.get("summary"), "risk_level": r.get("risk_level"),
            "reversibility": r.get("reversibility"), "feature": r.get("feature"),
            "kind": r.get("kind"), "evidence": _evidence(r),
            "link": _card_link(r),
            **dict(zip(("job_id", "prep_done"), _card_job(r))),     # null when absent (card_job, now-tray v1.6)
            # §6.1 human_task feed export (additive; None on legacy/unarmed rows).
            "block_task": r.get("block_task"), "blocks_what": r.get("blocks_what"),
            "snoozed_until": r.get("snoozed_until"),
            # Who answered and where (attention part 1). Additive; installed apps ignore unknown keys.
            "answered_by": r.get("answered_by"), "answer_surface": r.get("answer_surface"),
            # The device's label only, never its paired-device id (attention_items does the same).
            "answer_device": _device_label(r.get("answer_device")),
            "option_n": r.get("option_n")} for r in rows]
    for e, r in zip(out, rows):
        _safe_retired(e, r)
    # R8 everything-to-history: submitted/discarded questionnaires appear as
    # pseudo-rows (kind='questionnaire') — nothing vanishes invisibly. Old
    # clients ignore the unknown kind (same additive discipline as /pending).
    try:
        qstore = QuestionnaireStore(); qstore.migrate()
        for q in qstore.history(limit):
            out.append(_safe_retired({
                "id": q["id"], "kind": "questionnaire", "from_agent": q["from_agent"],
                "question": q["title"], "options": [], "created_at": q["created_at"],
                "answered_at": q.get("submitted_at") or q.get("discarded_at"),
                "answer": None, "answer_text": None, "status": q["status"],
                "summary": q.get("summary"), "feature": q.get("feature"),
                "questionnaire": {"question_count": q["question_count"],
                                  "answered_count": q.get("answered_count", 0),
                                  "draft_rev": q["draft_rev"]},
                # Each question with the answer it ended with (additive; installed apps ignore it).
                "questions": q.get("questions") or [],
            }, q))
        out.sort(key=lambda r: r.get("answered_at") or "", reverse=True)
        out = out[:limit]
    except Exception as e:  # noqa: BLE001 — never let questionnaires break the history feed
        print(f"[watch_gateway] questionnaire history merge failed: {e}", file=sys.stderr)
    return _json({"ok": True, "history": out})


# A card id as agents write it in chat: its prefix + the 8-hex head of the full id (apr_539091a7 for
# apr_539091a7_93834637). A card chip opens the card by that short form (Shaw order 2026-12-03, gm msg_d2959ffb).
_SHORT_CARD_ID = re.compile(r"^(apr|qnr)_[0-9a-f]{8}$")
_SHORT_ID_MAX_IDS = 5   # at most this many ids in a short id's 409; "more": true says the list is cut


def _resolve_card_id(db_path, table, cid):
    """The full id a card reference names: (full_id, None) for a full id (passed through; the store's get() decides)
    or a short id with exactly one card; (None, None) when no card has that head; (None, [ids]) when more than one
    does. `table` is a fixed table name from the caller, never request text."""
    if not _SHORT_CARD_ID.match(cid or ""):
        return cid, None
    import sqlite3
    c = sqlite3.connect(db_path, timeout=30)
    try:
        # GLOB on a literal prefix walks the id index; the head is hex, so it holds no GLOB metacharacters.
        ids = [r[0] for r in c.execute(f"SELECT id FROM {table} WHERE id GLOB ? ORDER BY id LIMIT ?",
                                         (cid + "_*", _SHORT_ID_MAX_IDS + 1))]
    finally:
        c.close()
    if len(ids) > 1:
        return None, ids
    return (ids[0] if ids else None), None


def _many_ids(ids):
    """A short id's 409 body: the first ids, and whether there were more."""
    return {"ids": ids[:_SHORT_ID_MAX_IDS], "more": len(ids) > _SHORT_ID_MAX_IDS}


async def handle_approval_detail(request):
    """One full ledger row, any status — the iOS detail screen (pending or past). Takes a short id too."""
    if not _authorized(request):
        return _json({"ok": False, "error": "unauthorized"}, status=401)
    store = ApprovalStore(); store.migrate()
    rid, many = _resolve_card_id(store.db_path, "approval_requests", request.match_info.get("id", ""))
    if many:
        return _json({"ok": False, "error": "more than one card has that id", **_many_ids(many)}, status=409)
    row = store.get(rid) if rid else None
    if not row:
        return _json({"ok": False, "error": "not found"}, status=404)
    if isinstance(row.get("options"), str):
        try: row["options"] = json.loads(row["options"])
        except ValueError: pass
    _safe_retired(row, dict(row))
    # Read from the stored evidence JSON, so before it is parsed below: the person's own words of a voice answer,
    # and friday_voice once that answer was reopened (the same two fields approval.py get prints).
    from approval_schema import voice_quote, reopened_from_surface
    row["answer_quote"] = voice_quote(row)
    row["reopened_from_surface"] = reopened_from_surface(row)
    row["link"] = _card_link(row)
    row["job_id"], row["prep_done"] = _card_job(row)                 # null when absent (card_job, now-tray v1.6)
    row["evidence"] = _evidence(row)
    secret_menu = _secret_menu(row) if row.get("kind") == "secret_form" else None   # from the stored JSON
    row["menu"] = _menu(row)
    if row.get("kind") == "secret_form":
        # The same gate as the list: the form's spec (rebuilt from known keys) only to an app that can answer it.
        if _client_answers_secret_forms(request) and secret_menu is not None:
            row["menu"] = secret_menu
        else:
            row = _secret_detail_echo(row)
    # §1.1(b) condition 3 — CAPABILITY-GATED FAIL-SAFE through the SAME chokepoint
    # as the list (gate_menu_rows_for_client). Without it, a non-capable client's
    # detail screen (GET /approvals/{id}) renders a raw un-hydrated multi-part
    # part-0 card as submittable — a flat part-0 answer to a 3-part question (the
    # wrong-answer class this lane kills; caught live on the operator's build-154,
    # 2026-08-26). Single-row -> pass [row], take [0]. Answered/past + single-part +
    # already-hydrated rows are no-ops.
    row = gate_menu_rows_for_client([row], request)[0]
    return _json({"ok": True, "approval": row})


# ---------------------------------------------------------------------------
# Attention (part 1): ONE list every surface reads — waiting cards, the Updates record and what was
# answered — plus the person's seen marks and timeout rules. Pure logic lives in attention_items /
# attention_push / attention_rules; these handlers only gather the inputs and serve the result.
# /pending-approvals and /history are untouched for the installed apps (golden-tested).
# ---------------------------------------------------------------------------

ATTENTION_TABS = ("waiting", "update", "answered")
ATTENTION_SURFACES = ("web", "phone", "watch", "chat")


def _attention_person(request=None):
    """Whose list this is. Every caller is the install's operator today (device tokens name no owner);
    this is the one seam multi-user replaces."""
    try:
        import notify_policy
        return notify_policy.install_user_and_zone()
    except Exception:  # noqa: BLE001 — an unreadable config is the default operator, UTC
        return "operator", ""


def _attention_query(q):
    """Validated GET /attention query -> dict, or raise ValueError (the handler answers 400)."""
    from datetime import datetime as _dt
    tabs = [t.strip() for t in (q.get("tab") or "waiting,update").split(",") if t.strip()]
    if not tabs or any(t not in ATTENTION_TABS for t in tabs):
        raise ValueError(f"tab must be a comma list of {', '.join(ATTENTION_TABS)}")

    def lim(name, default, top):
        raw = q.get(name)
        if raw is None:
            return default
        try:
            v = int(raw)
        except (TypeError, ValueError):
            raise ValueError(f"{name} must be an integer")
        if not 1 <= v <= top:
            raise ValueError(f"{name} must be 1..{top}")
        return v
    since = q.get("since")
    if since:
        try:
            _dt.fromisoformat(since.replace("Z", "+00:00"))
        except ValueError:
            raise ValueError("since must be an ISO time")
    agents = None
    if q.get("agents") is not None:
        agents = [a.strip() for a in q.get("agents").split(",") if a.strip()]
        if len(agents) > 500:
            raise ValueError("agents takes at most 500 ids")
    return {"tabs": tabs, "limit_updates": lim("limit_updates", 100, 500),
            "limit_answered": lim("limit_answered", 50, 200), "since": since or None, "agents": agents}


def _attention_rule_maps(astore):
    try:
        import attention_rules
        if astore.armed:
            rs = attention_rules.RuleStore(astore)
            return rs.reminders(), rs.on_behalf_map()
    except Exception as e:  # noqa: BLE001 — rules never break the list
        log.warning(f"attention: rule state unreadable: {e!r}")
    return {}, {}


def _attention_build(request, query):
    """The GET /attention body. Sync (the permission scan touches tmux): run it in the executor."""
    import dataclasses
    from datetime import datetime as _dt, timezone as _tz
    import attention_items as AI
    import notify_policy
    tabs, agents, since = query["tabs"], query["agents"], query["since"]
    keep = (lambda a: a in agents) if agents is not None else (lambda a: True)
    person, tz = _attention_person(request)
    now = _dt.now(_tz.utc)
    store = ApprovalStore(); store.migrate()
    astore = AttentionStore(); astore.migrate()
    reminders, on_behalf = _attention_rule_maps(astore)
    cached = _agents_cache.get("data")
    states = {r.get("id"): r.get("state") for r in cached} if isinstance(cached, list) else {}
    default_level, levels = _sup_push_levels(person)
    gate_holds, hold_state_fn = _sup_hold_states()
    ctx = AI.Ctx(person=person, prefs=notify_policy.load_prefs(_data_dir(), person), tz=tz, now=now,
                 agent_states=states, reminders=reminders, on_behalf=on_behalf,
                 levels=levels, default_level=default_level, gate_holds=gate_holds, hold_state_fn=hold_state_fn)

    # Waiting is always computed (the counts need it), filtered by agent before anything else.
    pending = [r for r in _pending_rows(request)
               if AI.kind_of(r) is not None and keep(r.get("from_agent") or r.get("session"))]
    try:
        qstore = QuestionnaireStore(); qstore.migrate()
        ctx = dataclasses.replace(ctx, urgency={q["id"]: q.get("urgency") for q in qstore.list_pending()})
    except Exception:  # noqa: BLE001
        qstore = None

    events = astore.list_events(since=since, limit=query["limit_updates"], agents=agents) \
        if "update" in tabs else []
    linked = store.get_many([e["source_id"] for e in events if e["kind"] == "done" and e.get("source_id")])
    answered_raw = []
    if "answered" in tabs:
        lim = query["limit_answered"]
        answered_raw = list(store.history(lim, agents=agents))       # filtered before the limit
        try:
            if qstore is not None:
                answered_raw += qstore.history(lim, agents=agents)
        except Exception as e:  # noqa: BLE001
            log.warning(f"attention: questionnaire history unreadable: {e!r}")
    ids = [r["id"] for r in pending] + [e["id"] for e in events] + [r["id"] for r in answered_raw]
    ctx = dataclasses.replace(ctx, seen=astore.seen_map(person, ids), cards=linked)
    waiting = [AI.from_pending_row(r, ctx) for r in pending]
    updates = [AI.from_event(e, ctx) for e in events]
    answered = []
    for r in answered_raw:
        it = AI.from_history(r, ctx)
        if it is None or not keep(it["agent"]):
            continue
        if since and (it["answered_at"] or "") < since:
            continue
        answered.append(it)
    answered = AI.order_answered(answered)[:query["limit_answered"]]
    counts = AI.counts(waiting)
    counts["updates_unread"] = astore.unread_count(person, agents=agents)
    items = []
    if "waiting" in tabs:
        items += AI.order_waiting(waiting)
    items += AI.order_updates(updates)
    items += answered
    return {"ok": True, "person": person, "rev": astore.rev(), "generated_at": now.isoformat(),
            "armed": bool(astore.armed), "counts": counts, "items": items}


async def handle_attention(request):
    import asyncio
    if not _authorized(request):
        return _json({"ok": False, "error": "unauthorized"}, status=401)
    try:
        query = _attention_query(request.query)
    except ValueError as e:
        return _json({"ok": False, "error": str(e)}, status=400)
    body = await asyncio.get_event_loop().run_in_executor(None, _attention_build, request, query)
    return _json(body)


def _attention_seen(request, ids, surface, may_approve):
    """POST /attention/seen, sync. Every id is validated first; a done note whose linked completion card
    is still pending is marked seen only after that card is accepted (and only for a caller holding
    approve; others just mark it seen)."""
    import attention_store as AS
    person, _ = _attention_person(request)
    store = ApprovalStore(); store.migrate()
    astore = AttentionStore(); astore.migrate()
    skipped, accepted, ok_ids = [], [], []
    evt = [i for i in ids if i.startswith("evt_")]
    known_evt = astore.exists(evt) if astore.armed else set()
    rows = store.get_many([i for i in ids if i.startswith("apr_")])
    perm_ids = None
    qstore = None
    for i in ids:
        if i.startswith("evt_") and i in known_evt:
            ev = astore.get(i)
            card = rows.get(ev.get("source_id")) if ev and ev.get("source_id") else None
            if ev and ev["kind"] == "done" and ev.get("source_id") and card is None:
                card = store.get(ev["source_id"])
            if card is not None and card.get("status") == "pending" and may_approve:
                # No surface given: the fleet bearer is the web; a paired device's surface stays unrecorded.
                dflt = None if _answer_device(request) else "web"
                res = apply_answer(store, card["id"], "accept", fire=False, surface=surface or dflt,
                                   answered_by="operator", device=_answer_device(request))
                after = store.get(card["id"]) or {}
                if res.get("ok") and (res.get("applied") or after.get("status") != "pending"):
                    accepted.append(card["id"])
                else:
                    skipped.append({"id": i, "why": f"accept_failed: {res.get('error') or 'not applied'}"})
                    continue
            ok_ids.append(i)
        elif i.startswith("apr_") and i in rows:
            ok_ids.append(i)
        elif i.startswith("qnr_"):
            if qstore is None:
                qstore = QuestionnaireStore(); qstore.migrate()
            if qstore.get(i):
                ok_ids.append(i)
            else:
                skipped.append({"id": i, "why": "unknown_id"})
        elif i.startswith("perm:"):
            if perm_ids is None:
                perm_ids = {r.get("id") for r in _perm_pseudo_rows()}
            (ok_ids.append(i) if i in perm_ids else skipped.append({"id": i, "why": "unknown_id"}))
        else:
            skipped.append({"id": i, "why": "unknown_id"})
    seen = 0
    if ok_ids:
        try:
            seen = astore.mark_seen(person, ok_ids, surface)
        except AS.AttentionNotArmed:
            skipped += [{"id": i, "why": "not_armed"} for i in ok_ids]
    return {"ok": True, "seen": seen, "accepted_cards": accepted, "skipped": skipped}


async def handle_attention_seen(request):
    import asyncio
    from scripts.device_tokens import scopes_allow
    if not _authorized(request):
        return _json({"ok": False, "error": "unauthorized"}, status=401)
    try:
        data = await request.json()
    except Exception:
        return _json({"ok": False, "error": "bad json"}, status=400)
    ids = data.get("ids") if isinstance(data, dict) else None
    if not isinstance(ids, list) or not ids or len(ids) > 200 or not all(isinstance(i, str) for i in ids):
        return _json({"ok": False, "error": "ids must be a list of 1..200 ids"}, status=400)
    surface = data.get("surface") if data.get("surface") in ATTENTION_SURFACES else None
    resolved, principal = _resolved_principal(request)
    if not resolved:
        principal = resolve_principal(request)
    may_approve = bool(principal) and scopes_allow(principal.get("scopes") or [], "approve")
    # A paired device is a phone or a watch: it cannot record a mark (or a card it accepts) as web or chat.
    # The fleet bearer (the API, legacy apps) is trusted to say which surface it is.
    if surface in ("web", "chat") and principal and principal.get("id") not in (None, "legacy"):
        surface = None
    body = await asyncio.get_event_loop().run_in_executor(
        None, _attention_seen, request, list(dict.fromkeys(ids)), surface, may_approve)
    return _json(body)


def _attention_rule_store():
    """(RuleStore with the person's defaults seeded, person), or (None, person) while unarmed."""
    import attention_rules as AR
    person, _ = _attention_person()
    astore = AttentionStore(); astore.migrate()
    if not astore.armed:
        return None, person
    rs = AR.RuleStore(astore)
    rs.seed_defaults(person)
    return rs, person


async def handle_attention_rules(request):
    import asyncio
    import attention_rules as AR
    if not _authorized(request):
        return _json({"ok": False, "error": "unauthorized"}, status=401)
    rule_id = request.match_info.get("id")
    body = None
    if request.method in ("POST", "PUT"):
        try:
            body = await request.json()
        except Exception:
            return _json({"ok": False, "error": "bad json"}, status=400)
        if not isinstance(body, dict):
            return _json({"ok": False, "error": "body must be an object"}, status=400)

    def work():
        rs, person = _attention_rule_store()
        meta = {"person": person, "available_actions": AR.available_actions(),
                "min_after_s": {t: AR.min_after_s(t) for t in AR.TRIGGERS}, "armed": rs is not None}
        if request.method == "GET":
            return 200, {"ok": True, **meta, "rules": rs.list(person) if rs else []}
        if rs is None:
            return 409, {"ok": False, "error": "not_armed",
                         "detail": "timeout rules arrive when m20261104_attention is armed"}
        if body is not None and "enabled" in body and not isinstance(body["enabled"], bool):
            return 422, {"ok": False, "error": "invalid", "detail": "enabled must be true or false"}
        try:
            if request.method == "POST":
                fields = {k: body.get(k) for k in ("trigger", "after_s", "actions", "scope_agent", "scope_kind",
                                                   "scope_risk", "name") if k in body}
                rule = rs.create(person, enabled=body.get("enabled", True), **fields)
                return 200, {"ok": True, **meta, "rule": rule}
            if request.method == "PUT":
                fields = {k: v for k, v in body.items() if k in AR.RuleStore.FIELDS}
                rule = rs.update(person, rule_id, **fields)
                return (200, {"ok": True, **meta, "rule": rule}) if rule else (404, {"ok": False, "error": "not found"})
            if rs.delete(person, rule_id):
                return 200, {"ok": True, "deleted": rule_id}
            return 404, {"ok": False, "error": "not found"}
        except AR.RuleInvalid as e:
            return 422, {"ok": False, "error": e.code, "detail": e.detail}
        except TypeError as e:
            return 422, {"ok": False, "error": "invalid", "detail": str(e)}
    status, out = await asyncio.get_event_loop().run_in_executor(None, work)
    return _json(out, status=status)


# ---------------------------------------------------------------------------
# Supervision (attention part 2a, plan §7.1): how closely each agent is watched, the roles, each project's default
# role, standing grants and the safety gate's switches file. The DB (supervision_store) is the source of truth;
# <data>/state/attention/gate.json is the hook's snapshot, rewritten after every write here, at startup and by the
# attention tick whenever its gen is behind the DB's. Every write: 409 not_armed while m20261104_supervision is
# unarmed, bumps the attention rev (so /events makes every surface refetch), then rewrites gate.json; a failed
# rewrite is 500 snapshot_failed while the DB change stands (the tick reconciles it).
# Writes that change more than one agent (role edits, a project's role, role/project/fleet grants) need `admin`
# on top of the route's verb: the fleet bearer ('*') or a device minted with admin.
# ---------------------------------------------------------------------------

SUP_LEVELS = [
    {"id": "watch_closely", "label": "Watch closely", "detail": "Anything in the four categories waits for you."},
    {"id": "check_in", "label": "Check in", "detail": "Only what you mark high-risk waits for you."},
    {"id": "let_them_run", "label": "Let them run", "detail": "Nothing waits. Agents work on their own."},
]
SUP_WAIT_CHOICES = [0, 60, 120, 300, 540]
SUP_CATEGORY_TEXT = {
    "outside_world": ("Outside-world actions",
                      "Sending email or messages, posting, deploying, pushing code, paid APIs"),
    "destructive": ("Destructive actions",
                    "Deleting files or data, force-pushing, stopping programs, changing system settings"),
    "outside_folder": ("Outside its folder", "Editing files outside the agent's project folder, secrets and keys"),
    "install": ("Installing software", "npm, pip and system packages, install scripts from the internet"),
}
SUP_UNGATED_RUNTIMES = ("codex", "grok")
SUP_GRANT_SOURCES = ("settings", "drawer")
SUP_PROTECTED_WITHIN_S = 24 * 3600
SUP_RECONCILE_EVERY_S = 60.0
_SUP_SESSION_RE = re.compile(r"^[0-9a-f-]{36}$")
_SUP_LOOPBACK_FIXED = ("127.0.0.1", "localhost", "::1")
_SUP_STATE = {"loopback": None, "reconciled_at": 0.0}
_SUP_FIELDS = ("level", "high_risk", "hold_wait_s")
_SUP_INVALID_FIELD = {"bad_level": "level", "bad_high_risk": "high_risk", "bad_hold_wait_s": "hold_wait_s",
                      "bad_name": "name", "unknown_role": "role_id", "bad_scope": "scope",
                      "bad_scope_ref": "scope_ref", "bad_category": "category", "bad_effect": "effect",
                      "bad_narrow": "narrow", "bad_folder": "narrow", "bad_agent": "agent",
                      "project_needs_role": "role_id", "bad_target": "agent"}
_SUP_INVALID_PASS = {"name_taken": "name_taken", "widen_not_allowed": "widen_not_allowed",
                     "deny_immutable": "deny_is_immutable"}


class _SupError(Exception):
    """A finished answer from deep inside a handler's work (status, body)."""

    def __init__(self, status, body):
        super().__init__(body.get("error"))
        self.status, self.body = status, body


def _sup_invalid(field, detail=None, error="invalid"):
    body = {"ok": False, "error": error, "field": field}
    if detail:
        body["detail"] = detail
    return _SupError(422, body)


def _sup_store():
    """The supervision store on the install's ledger (approval_config.db_path, which follows $ORCHESTRA_DIR)."""
    import supervision_store as SS
    return SS.SupervisionStore()


def _sup_data() -> str:
    return str(ORCH_DIR)


def _sup_registry() -> dict:
    reg = _load_json(Path(_sup_data()) / "registry.json")
    return reg if isinstance(reg, dict) else {}


def _sup_reg_agents(registry) -> dict:
    a = (registry or {}).get("agents")
    return a if isinstance(a, dict) else {}


def _sup_base(agent) -> str:
    import supervision_store as SS
    return SS.base_agent(agent or "")


def _sup_known_agent(agent, registry):
    """The registry id for `agent` (exact, else the -genN-stripped id), or None."""
    reg = _sup_reg_agents(registry)
    if agent in reg:
        return agent
    b = _sup_base(agent)
    if b in reg:
        return b
    for k in reg:
        if _sup_base(k) == b:
            return k
    return None


def _sup_live_fence() -> bool:
    """True when a test is about to touch the live install's gate files (refused, like the live-DB fence)."""
    import approval_config
    if not approval_config.under_pytest():
        return False
    try:
        live = os.path.realpath(str(approval_config.LIVE_ORCHESTRA_DIR))
    except Exception:  # noqa: BLE001
        return True
    return os.path.realpath(_sup_data()) == live


def _tailscale_ipv4() -> list:
    """`tailscale ip -4` when the command exists; [] otherwise (never raises)."""
    import shutil
    import subprocess
    exe = shutil.which("tailscale")
    if not exe:
        return []
    try:
        out = subprocess.run([exe, "ip", "-4"], capture_output=True, text=True, timeout=3).stdout or ""
    except Exception:  # noqa: BLE001
        return []
    return [x.strip() for x in out.splitlines() if re.fullmatch(r"\d{1,3}(\.\d{1,3}){3}", x.strip())]


def _sup_loopback_hosts(refresh=False) -> list:
    """The fixed three plus this box's tailscale IPv4 (review 15). Looked up once per process (startup)."""
    if refresh or _SUP_STATE["loopback"] is None:
        hosts = list(_SUP_LOOPBACK_FIXED)
        for ip in _tailscale_ipv4():
            if ip not in hosts:
                hosts.append(ip)
        _SUP_STATE["loopback"] = hosts
    return list(_SUP_STATE["loopback"])


def _sup_gateway_url() -> str:
    host = GATEWAY_HOST if GATEWAY_HOST not in ("", "0.0.0.0", "::") else "127.0.0.1"
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    return f"http://{host}:{GATEWAY_PORT}"


def _sup_hr(v) -> list | None:
    if v is None:
        return None
    if isinstance(v, str):
        try:
            v = json.loads(v)
        except ValueError:
            return None
    return list(v) if isinstance(v, (list, tuple)) else None


def _sup_policy(r) -> dict:
    return {"level": r.level, "high_risk": list(r.high_risk), "hold_wait_s": int(r.hold_wait_s)}


def _sup_default(rows) -> dict:
    """The person's default as GET /supervision shows it: stored fields over the built-in Let them run."""
    row = rows.get("") if isinstance(rows.get(""), dict) else None
    out = {"level": "let_them_run", "high_risk": [], "hold_wait_s": 0, "source": "builtin"}
    if row:
        if row.get("level"):
            out["level"] = row["level"]
        hr = _sup_hr(row.get("high_risk"))
        if hr is not None:
            out["high_risk"] = hr
        if row.get("hold_wait_s") is not None:
            out["hold_wait_s"] = int(row["hold_wait_s"])
        out["source"] = row.get("source") or "seed"
    return out


def _sup_snapshot(ss, person, registry=None) -> dict:
    """gate.json's fields from the DB (§2.2): every registry agent's resolved settings, the default, the gen."""
    import gate_policy as GP
    registry = _sup_registry() if registry is None else registry
    resolved = GP.resolve_all(ss, person, registry, _sup_data())
    d = _sup_default(ss.person_rows(person))
    return {"person": person, "gateway_url": _sup_gateway_url(), "loopback_hosts": _sup_loopback_hosts(),
            "default": {k: d[k] for k in _SUP_FIELDS},
            "agents": {a: dict(_sup_policy(r), role=r.role_id) for a, r in resolved.items()},
            "gen": ss.gen()}


def _sup_write_gate(ss, person, registry=None, *, mode_if_unset=False, mode=None) -> dict:
    """Rewrite gate.json from the DB. mode_if_unset: when no valid mode is set yet, write the install's
    `[gate] default_mode` (off unless configured; "off" is left unwritten so a later default still applies).
    A mode already set always survives (D3: an admin's 'off' survives every restart). Raises on a failed write."""
    import gate_config as GC
    if _sup_live_fence():
        raise RuntimeError("refusing to write the live gate.json under pytest")
    fields = _sup_snapshot(ss, person, registry) if ss is not None and ss._is_armed() else {}
    if mode is not None:
        fields["mode"] = mode
    elif mode_if_unset:
        cur = GC.read_gate_raw(_sup_data())
        if not cur or cur.get("mode") not in GC.MODES:
            try:
                import notify_policy
                raw = notify_policy._config()
            except Exception:  # noqa: BLE001 — an unreadable config is the shipped default (off)
                raw = {}
            dm = GC.default_mode(raw)
            if dm != "off":
                fields["mode"] = dm
    return GC.write_gate(_sup_data(), **fields)


def _sup_bump_rev():
    """Bump the attention rev so /events makes every surface refetch. Never raises."""
    try:
        astore = AttentionStore(); astore.migrate()
        if astore.armed:
            astore._write(lambda c: (None, True))
    except Exception as e:  # noqa: BLE001
        log.warning(f"supervision: attention rev not bumped: {e!r}")


def _sup_after_write(ss, person):
    """Every write's tail: bump rev, rewrite gate.json; a failed rewrite -> 500 snapshot_failed."""
    _sup_bump_rev()
    try:
        _sup_write_gate(ss, person)
    except Exception as e:  # noqa: BLE001 — the DB change stands; the attention tick reconciles the file
        log.error(f"supervision: gate.json rewrite failed: {e!r}")
        raise _SupError(500, {"ok": False, "error": "snapshot_failed",
                              "detail": "saved, but the gate's snapshot file could not be rewritten"})


def _sup_armed_store():
    ss = _sup_store()
    if not ss._is_armed():
        raise _SupError(409, {"ok": False, "error": "not_armed",
                              "detail": "supervision arrives when m20261104_supervision is armed"})
    return ss


def _sup_is_admin(request) -> bool:
    from scripts.device_tokens import scopes_allow
    resolved, principal = _resolved_principal(request)
    if not resolved:
        principal = resolve_principal(request)
    return bool(principal) and scopes_allow(principal.get("scopes") or [], "admin")


def _sup_need_admin(request):
    if not _sup_is_admin(request):
        raise _SupError(403, {"ok": False, "error": "forbidden", "needed_scope": "admin"})


def _sup_runtime(aid, reg_row, cache_rows) -> str:
    rt = reg_row.get("runtime") if isinstance(reg_row, dict) else None
    if not isinstance(rt, str) or not rt:
        c = cache_rows.get(aid) or {}
        rt = c.get("runtime") or c.get("provider")
    return str(rt or "claude").lower()


def _sup_iso(ts) -> str | None:
    from datetime import datetime as _dt, timezone as _tz
    try:
        return _dt.fromtimestamp(float(ts), _tz.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def _sup_gate_status(aid, runtime, mode, kill, seen, reg_row, now_s) -> dict:
    """§5.4: protected | observing | off | not_seen | not_supported."""
    import gate_config as GC
    if runtime in SUP_UNGATED_RUNTIMES:
        return {"status": "not_supported", "label": "Can't be gated yet"}
    if kill or mode not in ("observe", "enforce"):
        return {"status": "off"}
    s = seen.get(GC._safe_name(aid)) or seen.get(GC._safe_name(_sup_base(aid)))
    info = {"seen_at": _sup_iso(s.get("ts")) if s else None, "session_id": s.get("session_id") if s else None}
    if mode == "observe":
        return {"status": "observing", **info}
    reg_sid = reg_row.get("session_id") if isinstance(reg_row, dict) else None
    try:
        fresh = s is not None and now_s - float(s.get("ts")) <= SUP_PROTECTED_WITHIN_S
    except (TypeError, ValueError):
        fresh = False
    if fresh and s.get("mode") == "enforce" and (not reg_sid or s.get("session_id") == reg_sid):
        return {"status": "protected", **info}
    return {"status": "not_seen", **info}


def _sup_role_json(r, asg) -> dict:
    used = {"projects": 0, "agents": 0}
    for (kind, _t), (rid, _src) in asg.items():
        if rid == r["id"]:
            used["projects" if kind == "project" else "agents"] += 1
    return {"id": r["id"], "name": r["name"], "description": r.get("description"), "level": r["level"],
            "high_risk": _sup_hr(r.get("high_risk")) or [], "hold_wait_s": int(r.get("hold_wait_s") or 0),
            "starter": r.get("starter"), "touched": bool(r.get("touched")), "used_by": used}


def _sup_projects(registry, asg) -> tuple:
    """({project key: [agents]}, {agent: project key | None}) over the registry, plus assigned keys with no agent."""
    import gate_policy as GP
    by_proj, of_agent = {}, {}
    for aid in _sup_reg_agents(registry):
        p = GP.project_of(aid, registry, _sup_data())
        of_agent[aid] = p
        if p:
            by_proj.setdefault(p, []).append(aid)
    for (kind, target) in asg:
        if kind == "project":
            by_proj.setdefault(target, [])
    return by_proj, of_agent


def _sup_body(ss, person, agents_filter=None) -> dict:
    """GET /supervision."""
    import time as _time
    import gate_classify as GCL
    import gate_config as GC
    import gate_policy as GP
    registry = _sup_registry()
    reg = _sup_reg_agents(registry)
    rows, roles, asg = ss.person_rows(person), ss.roles(person), ss.assignments(person)
    roles_by = {r["id"]: r for r in roles}
    gate = GC.read_gate(_sup_data())
    mode, kill = gate.get("mode", "off"), GC.kill_switch(_sup_data())
    seen = GC.seen(_sup_data())
    cached = _agents_cache.get("data")
    cache_rows = {r.get("id"): r for r in cached if isinstance(r, dict)} if isinstance(cached, list) else {}
    by_proj, of_agent = _sup_projects(registry, asg)
    keep = (lambda a: a in agents_filter) if agents_filter is not None else (lambda a: True)
    now_s = _time.time()
    agents = []
    for aid in sorted(reg):
        if not keep(aid):
            continue
        row = reg.get(aid) if isinstance(reg.get(aid), dict) else {}
        project = of_agent.get(aid)
        r = GP.resolve(rows, roles_by, asg, aid, project)
        own = rows.get(_sup_base(aid)) or {}
        runtime = _sup_runtime(aid, row, cache_rows)
        role = ({"id": r.role_id, "name": roles_by[r.role_id]["name"], "source": r.role_source}
                if r.role_id in roles_by else None)
        agents.append({
            "agent": aid, "runtime": runtime, "project": project, "role": role,
            "override": {"level": own.get("level"), "high_risk": _sup_hr(own.get("high_risk")),
                         "hold_wait_s": own.get("hold_wait_s")},
            "effective": _sup_policy(r),
            "gate": _sup_gate_status(aid, runtime, mode, kill, seen, row, now_s)})
    projects = []
    for key in sorted(by_proj):
        members = sorted(a for a in by_proj[key] if keep(a))
        if agents_filter is not None and not members:
            continue
        a = asg.get(("project", key))
        projects.append({"key": key, "label": os.path.basename(key.rstrip("/")) or key,
                         "role_id": a[0] if a else None, "agents": members})
    categories = [{"id": c, "label": SUP_CATEGORY_TEXT.get(c, (c, ""))[0], "detail": SUP_CATEGORY_TEXT.get(c, ("", ""))[1],
                   "actions": [{"id": k, "label": v} for k, v in GCL.ACTIONS.get(c, {}).items()]}
                  for c in GCL.CATEGORIES]
    return {"ok": True, "person": person, "armed": bool(ss._is_armed()), "gate_mode": mode, "kill_switch": kill,
            "default": _sup_default(rows), "levels": SUP_LEVELS, "wait_choices": SUP_WAIT_CHOICES,
            "categories": categories, "roles": [_sup_role_json(r, asg) for r in roles],
            "projects": projects, "agents": agents, "gen": ss.gen()}


def _sup_level_person_made(r, rows, roles_by, asg, agent, project) -> bool:
    """§9: did the agent's resolved LEVEL come from something a person chose?"""
    import gate_policy as GP
    src = (r.sources or {}).get("level")
    a = _sup_base(agent)
    if src == "agent":
        return (rows.get(a) or {}).get("source") == "person"
    if src in ("role", "project_role"):
        got = asg.get(("agent", a) if src == "role" else ("project", project))
        role = roles_by.get(r.role_id) or {}
        return bool(got and got[1] == "person") or GP._role_person_made(role)
    if src == "default":
        return (rows.get("") or {}).get("source") == "person"
    return False


def _sup_push_levels(person) -> tuple:
    """(default_level, {agent: level}) for attention_items.Ctx: ONLY levels a person chose (§9). The release seeds
    (Let them run default, Hands-off project roles, untouched starters) never reach decide_push, so at release
    this is (None, {}) and push is part 1's. Unarmed or unreadable -> (None, {})."""
    try:
        import gate_policy as GP
        ss = _sup_store()
        if not ss._is_armed():
            return None, {}
        registry = _sup_registry()
        rows, roles, asg = ss.person_rows(person), ss.roles(person), ss.assignments(person)
        roles_by = {r["id"]: r for r in roles}
        d = rows.get("") or {}
        default_level = d.get("level") if d.get("source") == "person" and d.get("level") in GP.LEVELS else None
        ids = set(_sup_reg_agents(registry)) | {a for a in rows if a} | {t for (k, t) in asg if k == "agent"}
        levels = {}
        for aid in ids:
            project = GP.project_of(aid, registry, _sup_data())
            r = GP.resolve(rows, roles_by, asg, aid, project)
            if _sup_level_person_made(r, rows, roles_by, asg, aid, project):
                levels[_sup_base(aid)] = r.level
        return default_level, levels
    except Exception as e:  # noqa: BLE001 — push falls back to part 1's decision, never breaks the list
        log.warning(f"supervision: push levels unreadable: {e!r}")
        return None, {}


def _sup_hold_states() -> tuple:
    """({hold id: state} for every live hold, a lookup for any other) for attention_items.Ctx: a gate card's
    blocking follows its hold. Unarmed or unreadable -> ({}, a lookup that answers None)."""
    try:
        ss = _sup_store()
        if not ss._is_armed():
            return {}, (lambda _hid: None)
        live = {h["id"]: h["state"] for h in ss.open_holds(("filing", "waiting", "open"))}

        def one(hid):
            try:
                h = ss.hold(hid)
                return h.get("state") if h else None
            except Exception:  # noqa: BLE001
                return None
        return live, one
    except Exception as e:  # noqa: BLE001
        log.warning(f"supervision: gate holds unreadable: {e!r}")
        return {}, (lambda _hid: None)


# ---- grants -----------------------------------------------------------------------------------------------------

def _sup_grant_who(g, role_names) -> str:
    scope, ref = g.get("scope"), g.get("scope_ref")
    if scope == "agent":
        return ref or "this agent"
    if scope == "session":
        return f"{g.get('agent') or 'an agent'} (this session)"
    if scope == "role":
        return f"agents with the role {role_names.get(ref) or ref}"
    if scope == "project":
        return f"agents in {os.path.basename(str(ref or '').rstrip('/')) or ref}"
    return "all agents"


def _sup_grant_label(g, role_names) -> str:
    import gate_policy as GP
    who = _sup_grant_who(g, role_names)
    who = who[:1].upper() + who[1:]
    what = GP.verb(g.get("narrow_action"), g.get("category"))
    if g.get("narrow_folder"):
        what += f" in {g['narrow_folder']}"
    if g.get("narrow_recipient"):
        what += f" to {g['narrow_recipient']}"
    if g.get("effect") == "deny":
        return f"{who} must ask before they {what}"
    return f"{who} may {what} without asking"


def _sup_grant_json(g, role_names) -> dict:
    import supervision_store as SS
    return {"id": g["id"], "scope": g["scope"], "scope_ref": g.get("scope_ref"), "agent": g.get("agent"),
            "category": g["category"],
            "narrow": {k: g[f"narrow_{k}"] for k in SS.NARROW_KEYS if g.get(f"narrow_{k}")},
            "effect": g["effect"], "state": g["state"], "source": g.get("source"), "source_card": g.get("source_card"),
            "said": g.get("said"), "proposed_by": g.get("proposed_by"), "created_at": g.get("created_at"),
            "created_by": g.get("created_by"), "revoked_at": g.get("revoked_at"),
            "label": _sup_grant_label(g, role_names), "applies": None, "overridden_by": None}


def _sup_grants_for_agent(ss, person, grants, agent, registry, role_names) -> list:
    """The grants that reach `agent` at any tier, each marked applies / overridden_by (the precedence contract,
    gate_policy.winner, probed with every action the grant names)."""
    import gate_classify as GCL
    import gate_policy as GP
    rows, roles, asg = ss.person_rows(person), ss.roles(person), ss.assignments(person)
    project = GP.project_of(agent, registry, _sup_data())
    r = GP.resolve(rows, roles, asg, agent, project)
    active = ss.grants(person, states=("active",))
    out = []
    for g in grants:
        sid = g.get("scope_ref") if g.get("scope") == "session" else None
        if g.get("scope") == "session":
            if not g.get("agent") or _sup_base(g["agent"]) != _sup_base(agent):
                continue
            tier = GP.SCOPE_RANK["session"]
        else:
            tier = GP.tier_of(g, agent=agent, session_id=None, project=project, resolved=r)
            if tier is None:
                continue
        j = _sup_grant_json(g, role_names)
        j["applies"] = False
        if g.get("state") != "active":
            out.append(j)
            continue
        over = None
        actions = [g["narrow_action"]] if g.get("narrow_action") else list(GCL.ACTIONS.get(g["category"], {}))
        for act in actions:
            hit = GCL.Hit(category=g["category"], action=act, detail="", folder=g.get("narrow_folder"),
                          recipient=g.get("narrow_recipient"))
            w = GP.winner(active, hit, agent=agent, session_id=sid, project=project, resolved=r)
            if w is None:
                continue
            if w["id"] == g["id"] or w.get("effect") == g.get("effect"):
                j["applies"], over = True, None          # it decides this call, or a same-effect grant does
                break
            over = over or w
        if over is not None:
            j["overridden_by"] = (f"{over['id']} ({_sup_grant_who(over, role_names)}: "
                                  f"{'off' if over.get('effect') == 'deny' else 'on'})")
        out.append(j)
    return out


def _sup_nearest_real(path) -> str:
    """realpath of the nearest existing ancestor, with the rest of the path re-attached (normalised)."""
    p = os.path.normpath(path)
    tail = []
    while p and not os.path.exists(p) and os.path.dirname(p) != p:
        tail.append(os.path.basename(p))
        p = os.path.dirname(p)
    return os.path.normpath(os.path.join(os.path.realpath(p), *reversed(tail)))


def _sup_check_narrow(category, narrow, *, allow_null=False):
    """§7.1 narrow validation; raises _SupError 422."""
    import gate_classify as GCL
    import supervision_store as SS
    if narrow is None:
        return {}
    if not isinstance(narrow, dict) or set(narrow) - set(SS.NARROW_KEYS):
        raise _sup_invalid("narrow", "narrow takes action, folder and recipient")
    for k, v in narrow.items():
        if v is None:
            if allow_null:
                continue
            raise _sup_invalid("narrow", f"{k} may not be null", error="widen_not_allowed")
        if not isinstance(v, str) or not v.strip():
            raise _sup_invalid("narrow", f"{k} must be a non-empty string")
    if narrow.get("action") is not None and narrow["action"] not in GCL.ACTIONS.get(category, {}):
        raise _sup_invalid("narrow", f"action must be one of {', '.join(GCL.ACTIONS.get(category, {}))}")
    if narrow.get("folder") is not None:
        if category not in ("outside_folder", "destructive"):
            raise _sup_invalid("narrow", "folder narrows only outside_folder and destructive")
        if not os.path.isabs(narrow["folder"]):
            raise _sup_invalid("narrow", "folder must be an absolute path")
    if narrow.get("recipient") is not None and category != "outside_world":
        raise _sup_invalid("narrow", "recipient narrows only outside_world")
    return narrow


def _sup_project_keys(ss, person, registry) -> set:
    by_proj, _ = _sup_projects(registry, ss.assignments(person))
    return set(by_proj)


def _sup_role_names(ss, person) -> dict:
    return {r["id"]: r["name"] for r in ss.roles(person, include_deleted=True)}


# ---- handlers -----------------------------------------------------------------------------------------------------

async def _sup_handle(request, fn, *, json_body=False):
    """Parse, run fn(request, body) -> (status, body) in the executor, map the store's errors."""
    import asyncio
    import supervision_store as SS
    if not _authorized(request):
        return _json({"ok": False, "error": "unauthorized"}, status=401)
    body = None
    if json_body:
        try:
            raw = await request.read()
            body = json.loads(raw) if raw.strip() else {}
        except Exception:
            return _json({"ok": False, "error": "bad json"}, status=400)
        if not isinstance(body, dict):
            return _json({"ok": False, "error": "body must be an object"}, status=400)

    def work():
        try:
            return fn(request, body)
        except _SupError as e:
            return e.status, e.body
        except SS.SupervisionNotArmed:
            return 409, {"ok": False, "error": "not_armed"}
        except SS.SupervisionBusy as e:
            return 503, {"ok": False, "error": "busy", "detail": str(e)}
        except SS.NotFound as e:
            return 404, {"ok": False, "error": "not_found", "detail": str(e)}
        except SS.Conflict as e:
            return 409, {"ok": False, "error": str(e)}
        except SS.Invalid as e:
            code = str(e)
            if code in _SUP_INVALID_PASS:
                return 422, {"ok": False, "error": _SUP_INVALID_PASS[code]}
            return 422, {"ok": False, "error": "invalid", "field": _SUP_INVALID_FIELD.get(code, code), "detail": code}
    status, out = await asyncio.get_event_loop().run_in_executor(None, work)
    return _json(out, status=status)


def _sup_fields(body, *, nullable) -> dict:
    """level / high_risk / hold_wait_s from a body (only the keys present), validated up front -> 422 by field."""
    import supervision_store as SS
    out = {}
    for f, check in (("level", SS._v_level), ("high_risk", SS._v_high_risk), ("hold_wait_s", SS._v_wait)):
        if f not in body:
            continue
        v = body[f]
        if v is None and not nullable:
            raise _sup_invalid(f, f"{f} may not be null")
        try:
            check(v)
        except SS.Invalid:
            raise _sup_invalid(f)
        out[f] = v
    return out


async def handle_supervision(request):
    def fn(req, _body):
        person, _ = _attention_person(req)
        try:
            q = _attention_query({"agents": req.query.get("agents")} if req.query.get("agents") is not None else {})
        except ValueError as e:
            return 400, {"ok": False, "error": str(e)}
        return 200, _sup_body(_sup_store(), person, q["agents"])
    return await _sup_handle(request, fn)


async def handle_supervision_default(request):
    def fn(req, body):
        _sup_need_admin(req)                       # the default applies to every agent without its own setting
        person, _ = _attention_person(req)
        ss = _sup_armed_store()
        fields = _sup_fields(body, nullable=False)
        ss.set_default(person, by=person, source="person", **fields)
        _sup_after_write(ss, person)
        return 200, _sup_body(ss, person)
    return await _sup_handle(request, fn, json_body=True)


async def handle_supervision_agent(request):
    def fn(req, body):
        person, _ = _attention_person(req)
        ss = _sup_armed_store()
        registry = _sup_registry()
        aid = _sup_known_agent(req.match_info["agent"], registry)
        if aid is None:
            return 404, {"ok": False, "error": "unknown_agent"}
        fields = _sup_fields(body, nullable=True)
        if "role_id" in body:
            rid = body["role_id"]
            if rid is not None and (not isinstance(rid, str) or not ss.role(rid) or ss.role(rid).get("deleted_at")):
                raise _sup_invalid("role_id", "no such role")
            ss.assign(person, "agent", aid, rid, by=person, source="person")
        if fields:
            ss.set_agent(person, aid, by=person, source="person", **fields)
        _sup_after_write(ss, person)
        out = _sup_body(ss, person)
        mine = next((a for a in out["agents"] if a["agent"] == aid), None)
        out["agent"] = mine
        out["gate"] = mine["gate"] if mine else None
        return 200, out
    return await _sup_handle(request, fn, json_body=True)


async def handle_supervision_project(request):
    def fn(req, body):
        person, _ = _attention_person(req)
        _sup_need_admin(req)
        ss = _sup_armed_store()
        key = req.match_info["key"]
        if key not in _sup_project_keys(ss, person, _sup_registry()):
            return 404, {"ok": False, "error": "unknown_project"}
        rid = body.get("role_id")
        if rid is None:
            raise _sup_invalid("role_id", "every project keeps a role")
        if not isinstance(rid, str) or not ss.role(rid) or ss.role(rid).get("deleted_at"):
            raise _sup_invalid("role_id", "no such role")
        ss.assign(person, "project", key, rid, by=person, source="person")
        _sup_after_write(ss, person)
        return 200, _sup_body(ss, person)
    return await _sup_handle(request, fn, json_body=True)


def _sup_roles_out(ss, person, with_grants=True) -> list:
    asg = ss.assignments(person)
    names = _sup_role_names(ss, person)
    out = []
    for r in ss.roles(person):
        j = _sup_role_json(r, asg)
        if with_grants:
            j["grants"] = [_sup_grant_json(g, names) for g in ss.grants(person, scope="role", scope_ref=r["id"])]
        out.append(j)
    return out


def _sup_one_role(ss, person, rid) -> dict:
    return next((r for r in _sup_roles_out(ss, person) if r["id"] == rid), None)


async def handle_supervision_roles(request):
    def fn(req, body):
        person, _ = _attention_person(req)
        if req.method == "GET":
            return 200, {"ok": True, "roles": _sup_roles_out(_sup_store(), person)}
        _sup_need_admin(req)
        ss = _sup_armed_store()
        rid = req.match_info.get("id")
        if req.method == "DELETE":
            try:
                gone = ss.delete_role(person, rid, by=person)
            except Exception as e:
                import supervision_store as SS
                if isinstance(e, SS.Conflict) and str(e) == "role_in_use":
                    used = _sup_role_json(ss.role(rid), ss.assignments(person))["used_by"]
                    return 409, {"ok": False, "error": "role_in_use", "used_by": used}
                raise
            _sup_after_write(ss, person)
            return 200, {"ok": True, "role": {"id": gone["id"], "name": gone["name"], "deleted_at": gone["deleted_at"]}}
        fields = _sup_fields(body, nullable=False)
        for k in ("name", "description"):
            if k in body:
                if body[k] is not None and not isinstance(body[k], str):
                    raise _sup_invalid(k)
                fields[k] = body[k]
        if req.path.endswith("/duplicate"):
            name = body.get("name")
            if name is not None and not isinstance(name, str):
                raise _sup_invalid("name")
            made = ss.duplicate_role(person, rid, by=person, name=name)
            _sup_after_write(ss, person)
            return 201, {"ok": True, "role": _sup_one_role(ss, person, made["id"])}
        if req.method == "POST":
            if not isinstance(fields.get("name"), str) or not fields["name"].strip():
                raise _sup_invalid("name", "a role needs a name")
            if "level" not in fields:
                raise _sup_invalid("level", "a role needs a level")
            made = ss.create_role(person, by=person, **fields)
            _sup_after_write(ss, person)
            return 201, {"ok": True, "role": _sup_one_role(ss, person, made["id"])}
        ss.update_role(person, rid, by=person, **fields)
        _sup_after_write(ss, person)
        return 200, {"ok": True, "role": _sup_one_role(ss, person, rid)}
    return await _sup_handle(request, fn, json_body=request.method in ("POST", "PUT"))


_SUP_GRANT_STATES = {"active": ("active",), "pending": ("pending",), "all": ()}


async def handle_grants(request):
    def fn(req, _body):
        import supervision_store as SS
        person, _ = _attention_person(req)
        ss = _sup_store()
        q = req.query
        states = []
        for s in (q.get("state") or "active,pending").split(","):
            s = s.strip()
            if s not in ("active", "pending", "revoked", "declined", "all"):
                return 400, {"ok": False, "error": "state must be active, pending or all"}
            if s == "all":
                states = []
                break
            states.append(s)
        scope = q.get("scope") or None
        if scope is not None and scope not in SS.SCOPES:
            return 400, {"ok": False, "error": f"scope must be one of {', '.join(SS.SCOPES)}"}
        grants = ss.grants(person, scope=scope, states=tuple(states))
        names = _sup_role_names(ss, person)
        if q.get("agent"):
            registry = _sup_registry()
            aid = _sup_known_agent(q["agent"], registry) or q["agent"]
            return 200, {"ok": True, "grants": _sup_grants_for_agent(ss, person, grants, aid, registry, names)}
        return 200, {"ok": True, "grants": [_sup_grant_json(g, names) for g in grants]}
    return await _sup_handle(request, fn)


async def handle_grant_create(request):
    def fn(req, body):
        import supervision_store as SS
        person, _ = _attention_person(req)
        ss = _sup_armed_store()
        registry = _sup_registry()
        scope, ref, cat = body.get("scope"), body.get("scope_ref"), body.get("category")
        effect = body.get("effect", "allow")
        if scope not in SS.SCOPES:
            raise _sup_invalid("scope")
        if cat not in SS.CATEGORIES:
            raise _sup_invalid("category")
        if effect not in SS.EFFECTS:
            raise _sup_invalid("effect")
        if effect == "deny" and scope not in ("agent", "session"):
            raise _sup_invalid("effect", "deny is for one agent or one session only")
        narrow = _sup_check_narrow(cat, body.get("narrow"))
        if scope in ("fleet", "role", "project"):
            _sup_need_admin(req)
        agent = None
        if scope == "fleet":
            if ref is not None:
                raise _sup_invalid("scope_ref", "a fleet grant has no scope_ref")
        elif not isinstance(ref, str) or not ref:
            raise _sup_invalid("scope_ref")
        elif scope == "agent":
            ref = _sup_known_agent(ref, registry)
            if ref is None:
                raise _sup_invalid("scope_ref", "unknown agent")
        elif scope == "role":
            r = ss.role(ref)
            if not r or r.get("deleted_at") or r.get("person") != person:
                raise _sup_invalid("scope_ref", "unknown role")
        elif scope == "project":
            if ref not in _sup_project_keys(ss, person, registry):
                raise _sup_invalid("scope_ref", "unknown project")
        elif scope == "session":
            if not _SUP_SESSION_RE.match(ref):
                raise _sup_invalid("scope_ref", "a session id is 36 characters of hex and dashes")
            if body.get("agent") is not None:
                agent = _sup_known_agent(body["agent"], registry) if isinstance(body["agent"], str) else None
                if agent is None:
                    raise _sup_invalid("agent", "unknown agent")
            # The session must be shown to belong to that agent (its registry row, its gate heartbeat, or a hold
            # the hook recorded), or a caller could label someone else's session with an agent they may see.
            # Without an agent, only an admin may grant on a bare session id.
            if agent is None:
                _sup_need_admin(req)
            elif not _sup_session_is_agents(ss, agent, ref, registry):
                raise _sup_invalid("scope_ref", "that session is not one of this agent's")
        if body.get("agent") is not None and scope != "session":
            raise _sup_invalid("agent", "agent names a session grant's agent only")
        source = body.get("source", "settings")
        if source not in SUP_GRANT_SOURCES:
            raise _sup_invalid("source")
        g = ss.create_grant(person, scope=scope, scope_ref=ref, category=cat, narrow=narrow, effect=effect,
                            source=source, by=person, agent=agent)
        _sup_after_write(ss, person)
        return 201, {"ok": True, "grant": _sup_grant_json(g, _sup_role_names(ss, person))}
    return await _sup_handle(request, fn, json_body=True)


def _sup_session_is_agents(ss, agent, session_id, registry) -> bool:
    """True when `session_id` is known to be `agent`'s: its registry row, its gate-seen heartbeat, or a gate hold."""
    import gate_config as GC
    base = GC.base_agent(agent)
    row = (registry.get("agents") or {}).get(agent) if isinstance(registry, dict) else None
    if isinstance(row, dict) and row.get("session_id") == session_id:
        return True
    try:
        for a, s in GC.seen(_sup_data()).items():
            if GC.base_agent(a) == base and isinstance(s, dict) and s.get("session_id") == session_id:
                return True
    except Exception:  # noqa: BLE001 — unreadable heartbeats are no evidence
        pass
    try:
        return any(GC.base_agent(a) == base for a in ss.session_agents(session_id))
    except Exception:  # noqa: BLE001
        return False


def _sup_grant_for_write(req, ss):
    g = ss.grant(req.match_info["id"])
    if g is None:
        raise _SupError(404, {"ok": False, "error": "not_found"})
    if g.get("scope") in ("fleet", "role", "project"):
        _sup_need_admin(req)
    return g


async def handle_grant_patch(request):
    def fn(req, body):
        import gate_classify as GCL
        import supervision_store as SS
        person, _ = _attention_person(req)
        ss = _sup_armed_store()
        extra = set(body) - {"narrow"}
        if extra:
            return 422, {"ok": False, "error": "field_not_patchable", "field": sorted(extra)[0]}
        g = _sup_grant_for_write(req, ss)
        if g["effect"] == "deny":
            return 422, {"ok": False, "error": "deny_is_immutable"}
        if g["state"] not in ("active", "pending"):
            return 409, {"ok": False, "error": "not_active"}
        narrow = body.get("narrow")
        if not isinstance(narrow, dict):
            raise _sup_invalid("narrow", "narrow must be an object")
        _sup_check_narrow(g["category"], narrow)
        n = dict(narrow)
        for k in ("action", "recipient"):
            if k in n and g.get(f"narrow_{k}") is not None:
                cur, nv = g[f"narrow_{k}"], n[k].strip().lower() if k == "recipient" else n[k]
                if nv != cur:
                    return 422, {"ok": False, "error": "widen_not_allowed", "field": k}
        if "folder" in n:
            cur = g.get("narrow_folder")
            if cur is not None:
                new_real = _sup_nearest_real(n["folder"])
                if not GCL.inside(new_real, _sup_nearest_real(cur)) or not GCL.inside(os.path.normpath(n["folder"]),
                                                                                       cur):
                    return 422, {"ok": False, "error": "widen_not_allowed", "field": "folder"}
            n["folder"] = os.path.normpath(n["folder"])
        try:
            out = ss.narrow_grant(g["id"], n, by=person)
        except SS.Conflict:
            return 409, {"ok": False, "error": "not_active"}
        _sup_after_write(ss, person)
        return 200, {"ok": True, "grant": _sup_grant_json(out, _sup_role_names(ss, person))}
    return await _sup_handle(request, fn, json_body=True)


async def handle_grant_delete(request):
    def fn(req, _body):
        import gate_cards
        import supervision_store as SS
        person, _ = _attention_person(req)
        ss = _sup_armed_store()
        g = _sup_grant_for_write(req, ss)
        try:
            if g["state"] == "pending":
                out = ss.decline_grant(g["id"], by=person)
                try:                      # its confirm card is moot now
                    ledger = ApprovalStore(); ledger.migrate()
                    for row in ledger.find_by_op_key(f"gate_grant:{g['id']}") or []:
                        if row.get("status") == "pending":
                            gate_cards.retire_card(ledger, row["id"], "declined in Settings")
                except Exception as e:  # noqa: BLE001
                    log.warning(f"supervision: confirm card for {g['id']} not retired: {e!r}")
            else:
                out = ss.revoke_grant(g["id"], by=person)
        except SS.Conflict:
            return 409, {"ok": False, "error": "not_active"}
        _sup_after_write(ss, person)
        return 200, {"ok": True, "grant": _sup_grant_json(out, _sup_role_names(ss, person))}
    return await _sup_handle(request, fn)


async def handle_gate_mode(request):
    def fn(req, body):
        import gate_config as GC
        person, _ = _attention_person(req)
        mode = body.get("mode")
        if mode not in GC.MODES:
            raise _sup_invalid("mode", f"mode must be one of {', '.join(GC.MODES)}")
        ss = _sup_store()
        if mode != "off" and not ss._is_armed():       # turning the gate OFF is never refused
            return 409, {"ok": False, "error": "not_armed"}
        _sup_bump_rev()
        try:
            _sup_write_gate(ss, person, mode=mode)
        except Exception as e:  # noqa: BLE001
            log.error(f"supervision: gate mode not written: {e!r}")
            return 500, {"ok": False, "error": "snapshot_failed"}
        return 200, {"ok": True, "mode": mode}
    return await _sup_handle(request, fn, json_body=True)


async def handle_gate_log(request):
    def fn(req, _body):
        import gate_config as GC
        try:
            limit = int(req.query.get("limit", 200))
        except (TypeError, ValueError):
            return 400, {"ok": False, "error": "limit must be an integer"}
        if not 1 <= limit <= 1000:
            return 400, {"ok": False, "error": "limit must be 1..1000"}
        lines = GC.read_log(_sup_data(), limit=limit, agent=req.query.get("agent") or None)
        return 200, {"ok": True, "lines": lines}
    return await _sup_handle(request, fn)


async def handle_gate_hold(request):
    def fn(req, _body):
        h = _sup_store().hold(req.match_info["id"])
        if not h:
            return 404, {"ok": False, "error": "not_found"}
        return 200, {"ok": True, "id": h["id"], "state": h["state"], "decision": h.get("decision"),
                     "card_id": h.get("card_id"), "agent": h["agent"], "hits": _sup_hr(h.get("hits")) or [],
                     "created_at": h.get("created_at"), "decided_at": h.get("decided_at")}
    return await _sup_handle(request, fn)


# ---- the tick and startup ---------------------------------------------------------------------------------------

def _supervision_tick(now=None):
    """Once per attention tick (sync, executor): seed (once per person; Hands-off for every new project folder),
    sweep dead waiting holds and retire their cards, release open holds a new grant covers, withdraw open holds
    whose card is gone, and rewrite gate.json when its gen is behind the DB's (at most once a minute). Never
    raises."""
    import time as _time
    try:
        import gate_cards
        import gate_config as GC
        import supervision_store as SS
        ss = _sup_store()
        if not ss._is_armed():
            return
        person, _ = _attention_person()
        registry = _sup_registry()
        ss.seed(person, SS.registry_project_keys(_sup_data(), registry))
        ledger = ApprovalStore(); ledger.migrate()
        changed = False
        for h in ss.sweep_stale(now=now):
            changed = True
            if h.get("card_id"):
                gate_cards.retire_card(ledger, h["card_id"], "the waiting hook stopped")
        if gate_cards.release_covered(ss, ledger, now=now, person=person, registry=registry, data_dir=_sup_data()):
            changed = True
        for h in ss.open_holds(("open",)):
            cid = h.get("card_id")
            if not cid:
                continue
            row = ledger.get(cid)
            if row is not None and row.get("status") not in ("expired", "retired", "discarded",
                                                               "resolved_elsewhere"):
                continue
            if ss.transition_hold(h["id"], "withdrawn", ("open",), now=now):
                changed = True
        if changed:
            _sup_bump_rev()
        t = _time.time()
        if t - _SUP_STATE["reconciled_at"] >= SUP_RECONCILE_EVERY_S:
            _SUP_STATE["reconciled_at"] = t
            cur = GC.read_gate_raw(_sup_data()) or {}
            if cur.get("gen") != ss.gen():
                _sup_write_gate(ss, person, registry)
    except Exception as e:  # noqa: BLE001 — the next tick tries again
        _attention_log_once(e)


def _supervision_startup_sync():
    """Startup (D3): seed, then write gate.json with the resolved snapshot; the configured default mode (off
    unless `[gate] default_mode` says otherwise) only when no mode is set yet. Only while the store is armed
    (unarmed: no file, so the hook stays off)."""
    try:
        if _sup_live_fence():
            return
        import supervision_store as SS
        ss = _sup_store()
        if not ss._is_armed():
            return
        person, _ = _attention_person()
        registry = _sup_registry()
        ss.seed(person, SS.registry_project_keys(_sup_data(), registry))
        _sup_loopback_hosts(refresh=True)
        _sup_write_gate(ss, person, registry, mode_if_unset=True)
    except Exception as e:  # noqa: BLE001 — never keep the gateway down for it; the tick reconciles
        log.error(f"supervision: startup gate.json not written: {e!r}")


async def _start_supervision(app):
    import asyncio
    await asyncio.get_event_loop().run_in_executor(None, _supervision_startup_sync)


# ---------------------------------------------------------------------------
# P1 fleet/business read endpoints (additive, read-only)
# ---------------------------------------------------------------------------

ORCH_DIR = Path(os.environ.get("ORCH_DIR", str(_data_dir())))
# Code lives next to this file; ORCH_DIR is the DATA dir under `orchestra up` (they differ).
CODE_SCRIPTS_DIR = Path(__file__).resolve().parent
_agents_cache = {"at": 0.0, "data": None, "refreshing": False, "reg_mtime": None, "event_mtime": None}
AGENTS_CACHE_S = 15.0   # ANSI-parse of the whole fleet takes ~6s; serve stale + refresh in bg


def _load_agent_status_mod():
    """Import scripts/agent-status.py (dash in name -> importlib). This is the
    REAL detector built by the orchestra-builder/Full-Audit line: it parses the
    Claude Code TUI's ANSI codes + checks for a live claude process on the pane
    tty. tmux session_activity is NOT a valid liveness signal (UI redraws)."""
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "agent_status", str(CODE_SCRIPTS_DIR / "agent-status.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


_agent_status_mod = None

def _agent_status():
    global _agent_status_mod
    if _agent_status_mod is None:
        _agent_status_mod = _load_agent_status_mod()
    return _agent_status_mod


def _tmux_session_names():
    import subprocess
    try:
        out = subprocess.run(["tmux", "list-sessions", "-F", "#{session_name}"],
                             capture_output=True, text=True, timeout=5).stdout
        return [s for s in out.splitlines() if s]
    except Exception:
        return []


def _load_json(path):
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return None


# Detector state -> app state. waiting_permission is surfaced as its own
# "waiting" state (it needs the operator); thinking folds into working. v2 detector
# (agent-state-truth) adds stranded_input + stalled — passed through.
_STATE_MAP = {"working": "working", "thinking": "working", "waiting_permission": "waiting",
              "idle": "idle", "stopped": "stopped", "unknown": "idle",
              "stranded_input": "stranded", "stalled": "stalled",
              # a headless seat whose supervisor gave up restarting its CLI (agent-status)
              "crashed": "crashed"}


# Voice-call annotation (§7.3): Arturo voice summaries + end-call transcripts route to canonical
# Claude gm (the operator decision 2026-08-25, single-gm; revert of the 08-21 gemini-gm reroute). The deep-brain
# / Live-engine host (gemini-orchestra-dev) is a SEPARATE concern (Tier-B, held) — this is delivery target only.
VOICE_BRAIN_SESSION = os.environ.get("VOICE_BRAIN_SESSION", "gm")
VOICE_STALE_AGE_S = 4 * 3600      # "live" older than this ...
VOICE_STALE_MTIME_S = 600         # ... with no file movement this long = stale


def _select_newest_live(entries, now, stale_age_s=VOICE_STALE_AGE_S, stale_mtime_s=VOICE_STALE_MTIME_S):
    """Pure selector (no IO): from `entries` = list of (call_dict, mtime), return the call_dict of
    the newest (max-mtime = most-recently-appended) status=='live' call, or None. Determinism when
    >1 is live: the most-recently-appended wins. Skips a crash-leftover stale file (a 'live' file
    started > stale_age_s ago whose mtime froze > stale_mtime_s ago is a proxy-crash remnant, not a
    call). Shared by _live_voice_call (annotation) and handle_active_voice_call (BUG1 client poll)."""
    for c, mtime in sorted(entries, key=lambda cm: cm[1], reverse=True):
        if not isinstance(c, dict) or c.get("status") != "live":
            continue
        started = c.get("started_at") or mtime
        if now - started > stale_age_s and now - mtime > stale_mtime_s:
            continue
        return c
    return None


def _live_voice_call():
    """Newest status=="live" call JSON -> {call_id, started_at} | None.
    ANNOTATION only — never a detector state (injection gates key on state).
    Stale guard: a live file older than 4h whose mtime froze >10m is a proxy
    crash leftover, not a call; skip it (primary fix = proxy drop-watchdog)."""
    import time as _time
    try:
        files = sorted((ORCH_DIR / "state" / "voice-calls").glob("vc_*.json"),
                       key=lambda p: p.stat().st_mtime, reverse=True)
    except OSError:
        return None
    entries = []
    for p in files[:10]:
        c = _load_json(p)
        if isinstance(c, dict) and not c.get("call_id"):
            c = {**c, "call_id": p.stem}      # preserve the original stem fallback
        try:
            mtime = p.stat().st_mtime
        except OSError:
            continue
        entries.append((c, mtime))
    c = _select_newest_live(entries, _time.time())
    if c is None:
        return None
    return {"call_id": c.get("call_id"), "started_at": c.get("started_at")}


def _resolve_sess_meta(reg_agents):
    """Map tmux_session -> (agent_name, meta), resolving collisions in favor of the
    ALIVE agent (gm identity incident 2026-08-16). Two registry records can share a
    session name when a rotation retires a predecessor but leaves its tmux_session
    pointing at the reused canonical name (e.g. 'gm'). Plain last-writer-wins could
    then label the LIVE pane with the RETIRED corpse's identity/generation. Rule: a
    non-retired record always wins the key over a retired one; among same-status
    records, last wins (legacy behavior). Missing tmux_session keys by agent name."""
    RETIRED = {"retired", "dead", "archived", "stopped"}
    sm = {}
    for name, meta in (reg_agents.items() if isinstance(reg_agents, dict) else []):
        if not isinstance(meta, dict):
            continue
        key = meta.get("tmux_session") or name
        incoming_retired = str(meta.get("status") or "").lower() in RETIRED
        if key in sm:
            _, cur_meta = sm[key]
            cur_retired = str(cur_meta.get("status") or "").lower() in RETIRED
            # keep the incumbent only if it's alive and the newcomer is retired
            if incoming_retired and not cur_retired:
                continue
        sm[key] = (name, meta)
    return sm


def _int_or_none(v):
    """An Int-typed client field: an int, or None. Never a string or a bool (the iOS app decodes
    /agents in one pass, and a wrong type in any row loses the whole list)."""
    return v if type(v) is int else None


def _str_or_none(v):
    """A String-typed client field: a non-empty str, or None (same one-pass decode as above)."""
    return v if isinstance(v, str) and v else None


def compute_agents():
    """Fleet liveness: the agent-status.py ANSI/process detector per live tmux
    session, merged with registry.json metadata (tier/machine/model/lineage)."""
    ast = _agent_status()
    voice = _live_voice_call()
    reg = _load_json(ORCH_DIR / "registry.json") or {}
    reg_agents = reg.get("agents", {}) if isinstance(reg, dict) else {}
    sess_meta = _resolve_sess_meta(reg_agents)
    sess_store = _load_json(ORCH_DIR / "state" / "agent-sessions.json") or {}

    def _generation_for(name, meta):
        """DB-FIRST (gm msg_95e1eaf3): registry.json is the identity-store projection and
        wins; agent-sessions.json then state/agents/<id>.json only fill a MISSING value."""
        g = meta.get("generation")
        if g not in (None, ""):
            return g
        srow = sess_store.get(name) if isinstance(sess_store, dict) else None
        if isinstance(srow, dict) and srow.get("generation") not in (None, ""):
            return srow.get("generation")
        blob = _load_json(ORCH_DIR / "state" / "agents" / f"{name}.json")
        if isinstance(blob, dict) and blob.get("generation") not in (None, ""):
            return blob.get("generation")
        return g

    out, seen = [], set()
    perm_present = set()
    agent_start = {}
    read_at = {}
    for sess in _tmux_session_names():
        seen.add(sess)
        read_at[sess] = _time_now()
        st = ast.get_agent_status(sess)
        agent_start[sess] = _proc_start_epoch(((st.get("process") or {}) if isinstance(st, dict) else {}).get("pid"))
        _pm = st.get("pending_menu") if isinstance(st, dict) else None
        if isinstance(_pm, dict) and _pm.get("kind") == "permission":
            perm_present.add(f"{sess}|{_perm_digest(sess, _pm.get('question') or '', _pm.get('context') or '')}")
        name, meta = sess_meta.get(sess, (sess, {}))
        ctx = (st.get("context_pct") or "").rstrip("%")
        out.append({
            "id": name, "tier": meta.get("tier"), "machine": meta.get("machine") or "vps",
            "model": st.get("model") or meta.get("model"),
            "generation": _generation_for(name, meta),
            "state": _STATE_MAP.get(st.get("state"), "idle"),
            "activity": st.get("activity") or "",
            "tool": st.get("tool") or "",
            # Int or null, never a string: the app decodes /agents in one pass with Int?, and a
            # string in ANY row loses the whole list (test_agents_context_pct_encoding.py).
            "context_pct": int(ctx) if ctx.isdigit() else None,
            # One reading, two named denominators (scripts/context_reading.py). Int or null.
            "context_pct_of_window": _int_or_none(st.get("context_pct_of_window")),
            "context_pct_of_budget": _int_or_none(st.get("context_pct_of_budget")),
            "cpu": (st.get("process") or {}).get("cpu"),
            # which CLI runs the seat (claude | codex | gemini | ...), from the detector's process
            # scan; None when no agent process was found. Additive.
            "provider": _str_or_none((st.get("process") or {}).get("runtime")),
            "tmux_session": sess,
            "unregistered": sess not in sess_meta,
            # When this seat's status was read (epoch s): a hook event after it is newer (overlay_hook_events).
            "state_read_at": read_at[sess],
            # v2 detector additive fields (agent-state-truth 2026-08-09)
            "confidence": st.get("confidence"),
            "state_age_s": st.get("state_age_s"),
            "stranded_age_s": (st.get("stranded") or {}).get("age_s"),
            "stranded_text": (st.get("stranded") or {}).get("text"),
            # §7.3: additive annotation, only ever on the voice-brain row
            "voice_call": voice if sess == VOICE_BRAIN_SESSION else None,
            # §2: cheap badge signal — True when detector emits pending_menu
            **({"has_pending_menu": True} if st.get("pending_menu") else {}),
            # A headless seat (scripts/headless_switch.py): read from its supervisor, not its
            # pane. A held question rides as a summary; it is not a pane menu (no pending_menu).
            **({"headless": True} if st.get("headless") else {}),
            **({"held_request": st["held_request"]} if isinstance(st.get("held_request"), dict) else {}),
        })
    # Every live session was just read, so this is the sweep that may observe a permission
    # prompt as gone (the /pending-approvals fast path reads only flagged sessions). Fail-open.
    _reap_absent_instances(perm_present, seen)

    # Registered agents with NO tmux session: "crashed" (red) ONLY if the agent
    # last self-reported as alive — always_on relics whose own state blob says
    # stopped/retired are long-dead registry leftovers, not fresh crashes
    # (GM triage 2026-08-09: kai-gm etc. dead since April). Those read offline.
    for sess, (name, meta) in sess_meta.items():
        if sess in seen:
            continue
        root_meta = reg_agents.get(meta.get("lineage_root")) if meta.get("lineage_root") else None
        if meta.get("test") is True or (isinstance(root_meta, dict) and root_meta.get("test") is True):
            # A test seat with no session, or an old generation of a test lineage: a leftover throwaway,
            # not a down agent.
            continue
        self_status = ""
        blob = _load_json(ORCH_DIR / "state" / "agents" / f"{name}.json")
        if isinstance(blob, dict):
            self_status = str(blob.get("status") or "")
        relic = self_status in ("stopped", "retired", "dead", "archived")
        crashed = bool(meta.get("always_on")) and not relic
        out.append({
            "id": name, "tier": meta.get("tier"), "machine": meta.get("machine"),
            "model": meta.get("model"), "generation": _generation_for(name, meta),
            "state": "crashed" if crashed else "offline",
            "activity": "No tmux session" if crashed else
                        (f"Not running (self-reported {self_status})" if relic else "Not running"),
            "tool": "", "context_pct": None, "context_pct_of_window": None,
            "context_pct_of_budget": None, "provider": None,
            "cpu": None, "tmux_session": sess, "unregistered": False,
        })

    get_pane = getattr(ast, "get_pane_id", None)
    panes = {}

    def _pane_event(sess):
        if not callable(get_pane):
            return None
        pane = (get_pane(sess) or "").lstrip("%")
        if not pane:
            return None
        panes[sess] = pane
        ev = _load_json(ORCH_DIR / "state" / "agent-events" / "panes" / f"{pane}.json")
        return ev if _hook_event_is_current(ev, agent_start.get(sess), sess in agent_start) else None

    _stamp_recency_and_subagents(out, _pane_event)
    _AGENT_PANES.clear()
    _AGENT_PANES.update(panes)
    _stamp_last_user_message(out)
    _stamp_lineage(out, reg_agents)
    _stamp_service_liveness(out, reg_agents)
    _stamp_chips(out, {name: meta for name, meta in sess_meta.values()})
    _stamp_org(out, reg_agents)

    rank = {"waiting": 0, "stranded": 1, "stalled": 2, "crashed": 3, "stopped": 4,
            "working": 5, "idle": 6, "offline": 7}
    out.sort(key=lambda a: (rank.get(a["state"], 9), -a.get("last_used_ts", 0), a["id"]))
    return out


def _listening_ports():
    """The set of TCP ports something listens on, from ONE `ss -ltn` (a refresh probes every service
    against this snapshot, not one ss per row). None when ss fails: then nothing is read as up."""
    import subprocess
    try:
        r = subprocess.run(["ss", "-ltn"], capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return None
    if r.returncode != 0:
        return None
    ports = set()
    for ln in r.stdout.splitlines()[1:]:
        cols = ln.split()
        if len(cols) >= 4 and cols[3].rpartition(":")[2].isdigit():
            ports.add(int(cols[3].rpartition(":")[2]))
    return ports


_SERVICE_PROBE_WARNED: list = []   # the import failure is printed once, not on every refresh


def _stamp_service_liveness(rows, reg_agents):
    """A seat whose registry runtime is "service" (a proxy or daemon registered as a seat) never runs an
    agent CLI, so the detector reads it stopped (pane, no CLI) or offline (no pane) even while it serves.
    Its liveness is its DECLARED probe (identity_store/status_reconcile.py SERVICE_PROBES, the table the
    reconciler uses): up -> idle "Service up (port N)"; probe fails -> offline "Service down (port N)";
    no declared probe -> offline "No declared probe". Never fails /agents."""
    svc = [r for r in rows if isinstance(reg_agents.get(r.get("id")), dict)
           and reg_agents[r["id"]].get("runtime") == "service"]
    if not svc:
        return
    try:
        from scripts.identity_store.status_reconcile import SERVICE_PROBES, service_is_live
    except Exception as e:  # noqa: BLE001 — the rows stay as the detector read them
        if not _SERVICE_PROBE_WARNED:
            _SERVICE_PROBE_WARNED.append(type(e).__name__)
            print(f"[agents] service probes skipped: {type(e).__name__}", flush=True)
        return
    ports = _listening_ports()
    for r in svc:
        probe = SERVICE_PROBES.get(r["id"]) or {}
        tmux = r.get("tmux_session") or r["id"]
        try:
            live, _why = service_is_live(
                r["id"], port_listening_fn=lambda p: ports is not None and p in ports,
                pane_has_child_fn=lambda _seat, _t=tmux: _pane_has_child(_t))
        except Exception:  # noqa: BLE001
            continue
        if not probe:
            what = None
        elif "port" in probe:
            what = f"port {probe['port']}"
        else:
            what = "its pane process"
        r["state"] = "idle" if live else "offline"
        # The probe is the reading now: drop the detector's menu flag and read time so the hook overlay
        # (overlay_hook_events skips a row with no state_read_at) and the waiting recheck leave this row alone.
        r.pop("has_pending_menu", None)
        r.pop("state_read_at", None)
        if "confidence" in r:       # only a pane row: the API reads a row WITH confidence as a live tmux session
            r["confidence"] = "probe"
        r["activity"] = ("No declared probe" if what is None else
                         f"Service up ({what})" if live else f"Service down ({what})")


def _pane_has_child(tmux):
    """By effect: a pane of this session (any window: -s) has a live child process (the service). The target is
    '=NAME:' (_st): measured, a bare '=NAME' prefix-matches another session for list-panes. False on any error."""
    import subprocess
    try:
        r = _tmux("list-panes", "-s", "-t", _st(tmux), "-F", "#{pane_pid}")
        for pp in (r.stdout or "").split():
            kids = subprocess.run(["pgrep", "-P", pp.strip()], capture_output=True, text=True, timeout=5)
            if kids.stdout.strip():
                return True
    except Exception as e:  # noqa: BLE001
        print(f"[agents] pane probe {tmux}: {type(e).__name__}", flush=True)
    return False


def _pane_sessions():
    """{pane_id: (session_name, session_created epoch or None)} for every live tmux pane."""
    r = _tmux("list-panes", "-a", "-F", "#{pane_id} #{session_created} #{session_name}")
    out = {}
    for line in (r.stdout or "").splitlines():
        parts = line.split(" ", 2)
        if len(parts) == 3 and parts[0] and parts[2]:
            out[parts[0]] = (parts[2], int(parts[1]) if parts[1].isdigit() else None)
    return out


def _stamp_lineage(rows, reg_agents):
    """root + lineage_role (canonical | green | retired) + lineage_state (a green's: prewarming |
    ready) on /agents rows, so the apps can nest a standby green under its seat and label an old
    generation (ios-watch-dev msg_cba15fe1, gm msg_b7f14aab). From the identity DB and the
    blue-green state files only, never from a seat's name. A row nothing proves, or that two
    roots claim, is left as it is (absent = draw as today). Never fails /agents.

    - green: state/wal/<root>.bg.json in PREWARMING or READY whose meta.green_pane_id is this
      row's pane AND that can be checked: its green_session_id is the session id of the
      generation behind this tmux session, and/or the tmux session is not older than
      green_spawned_at (tmux reuses pane ids after a server restart). A SOLO file can keep an
      old pane id: never a green.
    - canonical: the canonical pointer's tmux_session (a provisional one is not a seat yet).
    - retired: the row's registry session_id is a generation with retired_at set that is not its
      root's canonical generation."""
    import sqlite3

    def _name(v):
        return v if isinstance(v, str) and v else None

    canon, canon_gen, gen_by_sid, gen_sid = {}, {}, {}, {}
    try:
        conn = sqlite3.connect(f"file:{ORCH_DIR / 'state' / 'orchestra-registry.db'}?mode=ro", uri=True, timeout=2)
        try:
            for gid, root, sid, retired in conn.execute(
                    "SELECT id, root, session_id, retired_at FROM generations"):
                gen_sid[gid] = sid
                if sid:
                    gen_by_sid[sid] = (gid, root, retired)
            for root, gid, sess, status in conn.execute(
                    "SELECT root, generation_id, tmux_session, status FROM canonical"):
                canon_gen[root] = gid
                if sess and status != "provisional":
                    canon.setdefault(sess, set()).add((root, gen_sid.get(gid)))
        finally:
            conn.close()
    except Exception:  # noqa: BLE001 — no identity DB: nothing to say
        return
    greens, panes = {}, None
    try:
        files = sorted((ORCH_DIR / "state" / "wal").glob("*.bg.json"))
    except OSError:
        files = []
    for f in files:
        d = _load_json(f)
        if not isinstance(d, dict) or d.get("state") not in ("PREWARMING", "READY"):
            continue
        meta = d.get("meta") if isinstance(d.get("meta"), dict) else {}
        pane, root = _name(meta.get("green_pane_id")), _name(d.get("root"))
        if not (pane and root):
            continue
        if panes is None:
            try:
                panes = _pane_sessions()
            except Exception:  # noqa: BLE001
                panes = {}
        sess, created = panes.get(pane, (None, None))
        if not sess:
            continue
        want_sid, spawned = _name(meta.get("green_session_id")), meta.get("green_spawned_at")
        sids = {s for _r, s in canon.get(sess, ())} - {None}
        checks = []
        if want_sid and sids:
            checks.append(want_sid in sids)
        if isinstance(spawned, (int, float)) and isinstance(created, int):
            checks.append(created >= spawned - 5)
        if checks and all(checks):
            greens.setdefault(sess, set()).add((root, d["state"].lower()))
    for r in rows:
        sess = r.get("tmux_session") or ""
        g, c = greens.get(sess, set()), {root for root, _s in canon.get(sess, ())}
        if g:
            if len(g) == 1 and len(c) <= 1 and _name(next(iter(g))[0]):
                root, state = next(iter(g))
                r["root"], r["lineage_role"], r["lineage_state"] = root, "green", state
            continue                                    # two roots claim this green or its session: say nothing
        if c:
            if len(c) == 1 and _name(next(iter(c))):
                r["root"], r["lineage_role"] = next(iter(c)), "canonical"
            continue
        meta = reg_agents.get(r.get("id") or "") if isinstance(reg_agents, dict) else None
        sid = _name(meta.get("session_id")) if isinstance(meta, dict) else None
        gen = gen_by_sid.get(sid) if sid else None
        if gen and gen[2] and _name(gen[1]) and canon_gen.get(gen[1]) != gen[0]:
            r["root"], r["lineage_role"] = gen[1], "retired"


def _stamp_last_user_message(rows):
    """last_user_message_at (ISO) on each row: the newest message a person sent that agent
    through the gateway (scripts/away.py last_person_message_at). Clients sort the Agents list
    by it. Absent when there is none. Never fails /agents."""
    try:
        import away as AW
        last = AW.last_person_message_at(ORCH_DIR)
    except Exception:  # noqa: BLE001
        return
    for r in rows:
        at = last.get(r.get("tmux_session") or "") or last.get(r.get("id") or "")
        if at:
            r["last_user_message_at"] = at


PENDING_CARDS_CACHE_S = 15
_pending_cards_cache = {"at": -1e18, "counts": {}}


def _pending_cards_by_author() -> dict:
    """seat -> count of its pending cards (waiting on a person), read at most every
    PENDING_CARDS_CACHE_S so the /agents refresh does not query the card store each time."""
    import time as _time
    now = _time.monotonic()
    if now - _pending_cards_cache["at"] < PENDING_CARDS_CACHE_S:
        return _pending_cards_cache["counts"]
    _pending_cards_cache["counts"] = _read_pending_cards_by_author()
    _pending_cards_cache["at"] = now
    return _pending_cards_cache["counts"]


def _read_pending_cards_by_author() -> dict:
    """Fail-open: no store, no counts (the chip falls back to the detector's state)."""
    try:
        store = ApprovalStore(); store.migrate()
        counts: dict = {}
        for r in store.pending_to_notify():
            a = r.get("from_agent")
            if a:
                counts[a] = counts.get(a, 0) + 1
        return counts
    except Exception:  # noqa: BLE001 — the chip falls back to the detector's state
        return {}


def _stamp_org(rows, reg_agents):
    """parent, project, names, role line, external and leadership on each row (scripts/agent_thread.py stamp_org;
    iOS spec 2026-12-30 §6.1 groups the list by them). Never fails /agents."""
    try:
        import agent_thread
        agent_thread.stamp_org(rows, ORCH_DIR, reg_agents)
    except Exception as e:  # noqa: BLE001
        print(f"[agents] org fields skipped: {type(e).__name__}", flush=True)


def _stamp_chips(rows, meta_by_name):
    """Add the one status chip every surface draws (scripts/agent_chip.py, docs/AGENT_CHIP.md)."""
    from scripts.agent_chip import chip_for
    cards = _pending_cards_by_author()
    try:
        import agent_thread
        by_root, root_of = agent_thread.pending_by_root(cards), agent_thread.base
    except Exception:  # noqa: BLE001 — the badge is extra; the chip is not
        by_root, root_of = None, None
    for r in rows:
        meta = meta_by_name.get(r.get("id")) or {}
        r["chip"] = chip_for(r, registry_runtime=meta.get("runtime"),
                             pending_cards=cards.get(r.get("id"), 0))
        # The seat's cards waiting on a person, a generation's included (the iOS list's needs-you badge).
        if by_root is not None:
            r["pending_cards"] = by_root.get(root_of(r.get("root") or r.get("id")), 0)


from subagent_files import (SUBAGENT_STALE_S, TAIL_STEPS as _SUBAGENT_TAIL_STEPS,  # noqa: E402
                            subagent_finished as _subagent_finished)
_SUBAGENT_TAIL_CACHE_MAX = 1024
# path -> (mtime, size, finished). A file is re-read only when it changes; /agents refreshes
# every few seconds and most subagent files are idle between refreshes.
_SUBAGENT_TAIL_CACHE: dict = {}


def count_running_subagents(transcript_path, now=None):
    """Subagents running now in the Claude session whose transcript is `transcript_path`
    (the Quest's subagent "moons"). Running = not finished (see _subagent_finished) and the
    file was written in the last 15 min. 0 when the session cannot be resolved."""
    import time as _time
    if not transcript_path or not str(transcript_path).endswith(".jsonl"):
        return 0
    sub = str(transcript_path)[:-len(".jsonl")] + os.sep + "subagents"
    now = _time.time() if now is None else now
    running = 0
    try:
        with os.scandir(sub) as it:
            entries = [e for e in it if e.name.startswith("agent-") and e.name.endswith(".jsonl")]
    except OSError:
        return 0
    for e in entries:
        try:
            st = e.stat()
        except OSError:
            continue
        if now - st.st_mtime > SUBAGENT_STALE_S:
            _SUBAGENT_TAIL_CACHE.pop(e.path, None)
            continue
        hit = _SUBAGENT_TAIL_CACHE.get(e.path)
        if hit and hit[0] == st.st_mtime and hit[1] == st.st_size:
            finished = hit[2]
        else:
            finished = _subagent_finished(e.path)
            _SUBAGENT_TAIL_CACHE[e.path] = (st.st_mtime, st.st_size, finished)
        if not finished:
            running += 1
    if len(_SUBAGENT_TAIL_CACHE) > _SUBAGENT_TAIL_CACHE_MAX:
        # entries of files nobody scans any more (a /clear, a rotation, a deleted file)
        for p in [p for p, v in _SUBAGENT_TAIL_CACHE.items() if now - v[0] > SUBAGENT_STALE_S]:
            _SUBAGENT_TAIL_CACHE.pop(p, None)
    return running


def _proc_start_epoch(pid):
    """When process `pid` started, as epoch seconds (Linux /proc); None when unknown."""
    try:
        pid = int(pid)
        with open(f"/proc/{pid}/stat") as f:
            fields = f.read().rsplit(")", 1)[1].split()
        start_ticks = int(fields[19])                 # field 22: starttime, in clock ticks since boot
        with open("/proc/stat") as f:
            btime = next(int(line.split()[1]) for line in f if line.startswith("btime "))
        return btime + start_ticks / os.sysconf("SC_CLK_TCK")
    except (TypeError, ValueError, OSError, StopIteration, IndexError):
        return None


def _hook_event_is_current(ev, agent_started, scanned=True):
    """A pane's hook-event file outlives its pane, and tmux reuses pane ids after a server restart,
    so a service pane can carry an agent's hook file from days ago. The file counts only when an
    agent process runs in the pane and the file was written after that process started. Where the
    start cannot be read (no /proc), the file is kept, as before."""
    if not isinstance(ev, dict):
        return False
    if not scanned:
        return True
    if agent_started is None:
        return _proc_start_epoch(os.getpid()) is None    # no /proc here: keep; else no agent: drop
    return float(ev.get("ts") or 0) >= agent_started - 1.0


def _stamp_recency_and_subagents(rows, pane_event, now=None):
    """Per row, from the pane's hook-event file (state-event-hook.py):
    - last_used_ts: ts of the last hook event (the operator 2026-08-09: most recently used first).
    - subagents: running subagent count for a live Claude seat, else 0. The event's
      transcript_path names the CURRENT session, so a /clear or a rotation follows it."""
    for a in rows:
        ts, subs = 0.0, 0
        if a.get("state") not in ("offline", "crashed"):
            try:
                ev = pane_event(a["tmux_session"])
                if isinstance(ev, dict):
                    ts = float(ev.get("ts") or 0)
                    if a.get("provider") == "claude":
                        subs = count_running_subagents(ev.get("transcript_path"), now=now)
            except Exception:  # noqa: BLE001 — a badge must never break fleet liveness
                pass
        a["last_used_ts"] = ts
        a["subagents"] = subs


def _registry_mtime():
    """Cheap stat of registry.json (0.0 on any error). A promotion/rotation
    rewrites this file; the /agents cache keys revalidation on it so a dead
    generation's fingerprint can't be served after a successor takes the name
    (the gm gen-9->10 incident 2026-08-16; PM-driver design §6.6 item 4)."""
    try:
        return (ORCH_DIR / "registry.json").stat().st_mtime
    except OSError:
        return 0.0


def _newest_event_mtime():
    """Cheap max-mtime of the Tier-0 status-event files
    (state/agent-events/panes/<pane>.json, written by state-event-hook.py on
    UserPromptSubmit->working / Stop->idle). The /agents cache keys revalidation
    on it so a status flip surfaces on the very next poll instead of waiting out
    AGENTS_CACHE_S — the message-send / agent-stop immediacy fix. 0.0 on any
    error (dir absent -> falls back to the TTL, no behaviour change)."""
    try:
        newest = 0.0
        d = ORCH_DIR / "state" / "agent-events" / "panes"
        with os.scandir(d) as it:
            for e in it:
                if e.name.endswith(".json"):
                    m = e.stat().st_mtime
                    if m > newest:
                        newest = m
        return newest
    except OSError:
        return 0.0


def _refresh_agents_cache():
    import time as _time
    # Snapshot registry mtime BEFORE the ~6s scan so a rotation landing DURING a
    # refresh isn't masked (the stamped mtime is <= the data it produced; a later
    # write bumps it and re-triggers). compute_agents reads registry.json itself.
    reg_mtime = _registry_mtime()
    # Snapshot the newest status-event mtime BEFORE the scan (same reasoning as
    # reg_mtime): an event landing DURING the refresh bumps it and re-triggers,
    # so a status flip is never masked by an in-flight scan.
    event_mtime = _newest_event_mtime()
    try:
        data = compute_agents()
        _agents_cache["data"] = data
        _agents_cache["at"] = _time.time()
        _agents_cache["reg_mtime"] = reg_mtime
        _agents_cache["event_mtime"] = event_mtime
        _tray_note_down(data)
    finally:
        _agents_cache["refreshing"] = False


def _tray_note_down(rows):
    """Each sweep records seats going down and coming back (away.note_down), the Now tray's "failed" items. Off under
    tests unless asked (ORCHESTRA_TRAY_DOWN_NOTES=0 in scripts/conftest.py); never breaks a sweep."""
    if os.environ.get("ORCHESTRA_TRAY_DOWN_NOTES", "1") == "0":
        return
    try:
        import away as AW
        AW.note_down(ORCH_DIR, rows or [], wait=False)   # never waits on the tray lock: a busy one skips this sweep
    except Exception as e:  # noqa: BLE001
        log.warning(f"tray down notes: {type(e).__name__}: {e}")


USAGE_CACHE_S = 60
_usage_cache = {"rows": None, "at": 0.0}


def _usage_rows_cached():
    """usage_meter rows for the enabled runtimes, recomputed at most every USAGE_CACHE_S."""
    import time as _time
    if _usage_cache["rows"] is not None and _time.time() - _usage_cache["at"] < USAGE_CACHE_S:
        return _usage_cache["rows"]
    from scripts import usage_meter
    from orchestra_cli.settings import load_settings
    try:
        enabled = load_settings().runtimes_enabled
    except Exception:  # noqa: BLE001 — an unreadable toml is doctor's to report; show every provider
        enabled = None
    polling = _kick_usage_poll()
    rows = usage_meter.usage_rows(ORCH_DIR, providers=enabled, polling=polling)
    _usage_cache["rows"], _usage_cache["at"] = rows, _time.time()
    return rows


_usage_poll_thread = {"t": None, "at": 0.0}
USAGE_POLL_DEADLINE_S = 60           # a run past this is abandoned (its thread is a daemon; the next kick may start anew)


def _kick_usage_poll() -> bool:
    """Start one scripts/usage_poll.py run in the background; returns whether polling is on ([usage]
    poll, default true; an unreadable toml is off). Single-flight and rate-limited: no new run while one
    is alive and within its deadline, and none within the poll interval of the last kick (the poller
    itself could not call anyone sooner: its per-login slot is that same interval). The cached rows are
    dropped only when a run wrote a snapshot ("ok"), so a read that finds nothing new keeps the cache.
    Never under pytest (a test must not send a real login anywhere)."""
    import threading
    import time as _time
    from scripts import usage_poll
    cfg = usage_poll.load_config()
    on = bool(cfg.get("poll"))
    if not on or os.environ.get("PYTEST_CURRENT_TEST"):
        return on
    now = _time.monotonic()
    t = _usage_poll_thread["t"]
    if t is not None and t.is_alive() and now - _usage_poll_thread["at"] < USAGE_POLL_DEADLINE_S:
        return on
    if now - _usage_poll_thread["at"] < usage_poll.interval_s(cfg.get("poll_s", usage_poll.POLL_MIN_S)):
        return on

    def _run():
        try:
            out = usage_poll.run(Path(ORCH_DIR))
        except Exception as e:  # noqa: BLE001 — a failed poll leaves the local sources
            print(f"[usage] poll failed: {type(e).__name__}", flush=True)
            return
        if any(o.get("outcome") == "ok" for o in (out or {}).get("outcomes") or []):
            _usage_cache["rows"] = None             # the next read shows the new reading
    _usage_poll_thread["t"] = threading.Thread(target=_run, name="usage-poll", daemon=True)
    _usage_poll_thread["at"] = now
    _usage_poll_thread["t"].start()
    return on
    t = _usage_poll_thread["t"]
    if t is not None and t.is_alive():
        return on

    def _run():
        try:
            usage_poll.run(Path(ORCH_DIR))
        except Exception as e:  # noqa: BLE001 — a failed poll leaves the local sources
            print(f"[usage] poll failed: {type(e).__name__}", flush=True)
        finally:
            _usage_cache["rows"] = None
    _usage_poll_thread["t"] = threading.Thread(target=_run, name="usage-poll", daemon=True)
    _usage_poll_thread["t"].start()
    return on


def _may_see_usage(request) -> bool:
    from scripts.device_tokens import scopes_allow
    resolved, principal = _resolved_principal(request)
    if not resolved:
        return False
    return principal is not None and scopes_allow(principal.get("scopes"), "usage")


async def handle_usage(request):
    import asyncio
    rows = await asyncio.get_event_loop().run_in_executor(None, _usage_rows_cached)
    return _json({"ok": True, "usage": rows, "as_of": _usage_cache["at"]})


def _time_now():
    import time as _time
    return _time.time()


# session -> pane id (no '%') from the last sweep, so a served row can find its seat's hook-event file.
_AGENT_PANES: dict = {}
# Hook states a served row takes over from the sweep. Only these two: a Notification's 'waiting_permission'
# carries no menu, and SessionEnd's 'stopped' is the sweep's to judge.
_HOOK_OVERLAY_STATES = {"working": "working", "idle": "idle"}


def overlay_hook_events(rows, read_event, pending_cards=None, now=None):
    """The /agents rows with each seat's NEWEST hook event laid over a sweep that read it earlier.

    /agents serves the last sweep while the next one (~6 s for the fleet) runs, so a seat that went idle
    -> working read 'idle' for that long (recording 12-03 10:21, gm msg_2b8e4a45: Shaw's message landed,
    the rail dropped gm out of WORKING for 2.5 s). The hook event is the push truth the next sweep will
    agree with: UserPromptSubmit/PreToolUse/PostToolUse/PreCompact -> working, Stop/SessionStart -> idle.
    Only an event written AFTER the row's own read (state_read_at) wins; an older one is already in it. A row the
    sweep read as waiting, or with a menu, is served as swept: only a screen read takes a menu down.
    read_event(session, after) returns that event dict or None. Rows are copied, never changed in place
    (the cache keeps the sweep's). Fail-open: a row that cannot be judged is served as swept."""
    now = _time_now() if now is None else now
    out = []
    for r in rows:
        try:
            read_at = r.get("state_read_at")
            if "confidence" not in r or not isinstance(read_at, (int, float)):
                out.append(r)
                continue
            ev = read_event(r.get("tmux_session"), read_at)
            new = _HOOK_OVERLAY_STATES.get(ev.get("state")) if isinstance(ev, dict) else None
            ts = float(ev.get("ts") or 0) if new else 0.0
            # Agreeing with the sweep changes nothing: its activity text is richer than the hook's. And no event hides
            # a menu the sweep read: PreToolUse/PreCompact can fire with a dialog still on screen (grok-gm on
            # 104d9b94), SessionStart maps to idle too, and the file is per pane, so a child `claude -p` there can
            # write Stop or SessionStart while the seat's question is up. Only the next sweep, which reads the
            # screen, takes a menu down (this event already started it); an answer clears it through the API.
            if not new or ts <= read_at or r.get("state") == new or \
                    r.get("has_pending_menu") or r.get("state") == "waiting":
                out.append(r)
                continue
            tool = str(ev.get("tool") or "") if new == "working" else ""
            o = dict(r)
            o.update({
                "state": new,
                "activity": (f"Active turn ({tool})" if tool else "Active turn") if new == "working" else "",
                "tool": tool,
                "confidence": "hook",
                "state_age_s": max(0, int(now - ts)),
                "state_source": "hook",
                "stranded_text": None,
                "stranded_age_s": None,
            })
            chip = o.get("chip")
            if isinstance(chip, dict) and chip.get("status") is not None:
                from scripts.agent_chip import chip_status
                cards = (pending_cards or {}).get(o.get("id"), 0)
                o["chip"] = {**chip, "status": chip_status(new, False, cards)}
            out.append(o)
        except Exception:  # noqa: BLE001 — never break /agents over one row
            out.append(r)
    return out


# A row the sweep read as waiting (or with a menu) is served as swept until the next sweep: up to AGENTS_CACHE_S plus
# the ~6 s scan. A dialog that closes without a hook event (the gateway's own /model switch answers its confirm dialog
# in about a second; neither the dialog nor the answer fires a hook) then kept the seat reading "needs you" for ~25 s,
# and the chat drew an "On screen" card over an idle screen (seen 2026-12-05). Only those rows are read again,
# one screen read each, once they are WAITING_RECHECK_S old.
WAITING_RECHECK_S = 2.0
WAITING_RECHECK_MAX = 8
_waiting_recheck = {"running": False}


def _waiting_row_due(r, now):
    read_at = r.get("state_read_at")
    return ((r.get("state") == "waiting" or bool(r.get("has_pending_menu")))
            and isinstance(read_at, (int, float)) and now - read_at >= WAITING_RECHECK_S)


def recheck_waiting_rows(rows, read_status, pending_cards=None, now=None):
    """The rows with each due waiting/menu row read again (read_status(session) -> the detector's dict).

    A fresh read that is no longer waiting and shows no menu takes the row down to what it reads now; one that still
    waits only moves its state_read_at. At most WAITING_RECHECK_MAX rows are read. Rows are copied, never changed in
    place. Fail-open: a row whose read fails is kept as it was. Returns (rows, changed)."""
    now = _time_now() if now is None else now
    out, changed, budget = [], False, WAITING_RECHECK_MAX
    for r in rows:
        if budget <= 0 or not isinstance(r, dict) or not _waiting_row_due(r, now):
            out.append(r)
            continue
        budget -= 1
        try:
            st = read_status(r.get("tmux_session") or r.get("id"))
            if not isinstance(st, dict) or not st.get("state"):
                out.append(r)
                continue
            o = dict(r)
            o["state_read_at"] = now
            changed = True
            new = _STATE_MAP.get(st.get("state"), "idle")
            if new == "waiting" or st.get("pending_menu"):
                out.append(o)
                continue
            o.update({
                "state": new,
                "activity": st.get("activity") or "",
                "tool": st.get("tool") or "",
                "confidence": st.get("confidence"),
                "state_age_s": st.get("state_age_s"),
                "state_source": "recheck",
            })
            o.pop("has_pending_menu", None)
            chip = o.get("chip")
            if isinstance(chip, dict) and chip.get("status") is not None:
                from scripts.agent_chip import chip_status
                cards = (pending_cards or {}).get(o.get("id"), 0)
                o["chip"] = {**chip, "status": chip_status(new, False, cards)}
            out.append(o)
        except Exception:  # noqa: BLE001 — never break /agents over one row
            out.append(r)
    return out, changed


def _recheck_waiting_in_cache():
    """Off the event loop: recheck the cached sweep's waiting rows and store the result, unless a full sweep replaced
    the cache meanwhile (its rows are newer than ours)."""
    try:
        data = _agents_cache.get("data")
        if not isinstance(data, list):
            return
        rows, changed = recheck_waiting_rows(data, _agent_status().get_agent_status,
                                             _pending_cards_cache.get("counts") or {})
        if changed and _agents_cache.get("data") is data:
            _agents_cache["data"] = rows
    finally:
        _waiting_recheck["running"] = False


def _read_newer_hook_event(session, after):
    """The seat's hook-event file when it was written after `after` (one stat; a read only then)."""
    pane = _AGENT_PANES.get(session)
    if not pane:
        return None
    path = ORCH_DIR / "state" / "agent-events" / "panes" / f"{pane}.json"
    try:
        if path.stat().st_mtime <= after:
            return None
    except OSError:
        return None
    ev = _load_json(path)
    return ev if isinstance(ev, dict) else None


async def handle_agents(request):
    """Stale-while-revalidate: never block a request on the ~6s fleet scan.
    Revalidation fires on the TTL OR when registry.json mtime changes (a
    promotion/rotation), so a name-reuse is visible within a poll — never a dead
    generation's row (gm gen-9->10 stale-cache incident)."""
    if not _authorized(request):
        return _json({"ok": False, "error": "unauthorized"}, status=401)
    import asyncio, time as _time
    stale = (_agents_cache["data"] is None
             or _time.time() - _agents_cache["at"] > AGENTS_CACHE_S
             or _agents_cache["reg_mtime"] != _registry_mtime()
             or _agents_cache.get("event_mtime") != _newest_event_mtime())
    if stale and not _agents_cache["refreshing"]:
        _agents_cache["refreshing"] = True
        if _agents_cache["data"] is None:
            # First call ever: compute synchronously (off the event loop).
            await asyncio.get_event_loop().run_in_executor(None, _refresh_agents_cache)
        else:
            asyncio.get_event_loop().run_in_executor(None, _refresh_agents_cache)
    rows = _agents_cache["data"] or []
    if not _waiting_recheck["running"] and any(isinstance(r, dict) and _waiting_row_due(r, _time.time()) for r in rows):
        _waiting_recheck["running"] = True
        asyncio.get_event_loop().run_in_executor(None, _recheck_waiting_in_cache)
    try:
        # The sweep's card counts as cached (never a card-store query on the event loop).
        rows = overlay_hook_events(rows, _read_newer_hook_event, _pending_cards_cache.get("counts") or {})
    except Exception:  # noqa: BLE001 — serve the sweep as it is
        pass
    _seq, went = _steer_delivered_since()
    if went:
        # The queued messages that went in the last STEER_DELIVERED_SHOW_S, on their seat's row (ids and times only):
        # the API turns these into its status-stream `send` event. Copies: the cached rows are shared.
        per = {}
        for it in went:
            per.setdefault(it["session"], []).append({"message_id": it["message_id"], "at": it["at"]})
        rows = [{**r, "steer_delivered": per[r.get("tmux_session")]}
                if isinstance(r, dict) and r.get("tmux_session") in per else r for r in rows]
    body = {"ok": True, "agents": rows, "as_of": _agents_cache["at"]}
    # The Now tray's fleet-wide fingerprint {version, top_id, count, changed_at} (None before the first build): the
    # API's status-stream poll turns a change into its `tray` event for the web, as it does steer_delivered.
    if request.headers.get("X-Tray-Listeners") == "1":
        import time as _t
        _tray_stream_seen["at"] = _t.time()        # the API's status stream has clients: it listens for `tray`
    body["tray"] = _tray_fp_current()
    # The same rows as GET /usage, for a caller that holds the usage verb: /agents itself is a
    # read route, and read alone does not show plan usage.
    if _may_see_usage(request):
        body["usage"] = await asyncio.get_event_loop().run_in_executor(None, _usage_rows_cached)
    return _json(body)


def _iter_clients():
    for p in sorted((ORCH_DIR / "state" / "clients").glob("*/client.json")):
        c = _load_json(p)
        if isinstance(c, dict):
            c.setdefault("slug", p.parent.name)   # some client.json lack slug
            if not c["slug"]:
                c["slug"] = p.parent.name
            yield c


def _project_links(c):
    links = []
    for u in (c.get("deployed_urls") or []):
        if isinstance(u, dict) and u.get("url"):
            links.append({"label": u.get("label") or "Live", "url": u["url"], "kind": "live"})
    for s in (c.get("netlify_sites") or []):
        if isinstance(s, str):
            links.append({"label": s, "url": f"https://{s}.netlify.app", "kind": "live"})
    return links[:6]   # keep cards sane


async def handle_projects(request):
    if not _authorized(request):
        return _json({"ok": False, "error": "unauthorized"}, status=401)
    projects = []
    for c in _iter_clients():
        projects.append({
            "slug": c.get("slug"), "name": c.get("name") or c.get("slug"),
            "status": c.get("status"), "pm_agent": c.get("pm_agent"),
            "meta": (c.get("service_scope") or c.get("industry") or ""),
            "links": _project_links(c),
        })
    # actives first, then prospects, then the rest
    order = {"active": 0, "pilot": 1, "prospect": 2}
    projects.sort(key=lambda p: (order.get(p["status"], 3), p["slug"] or ""))
    return _json({"ok": True, "projects": projects})


# ---------------------------------------------------------------------------
# CRM People passthrough (crm-pipeline-split spec §4.4) — iOS keeps its single
# bearer origin; the gateway proxies the Node API's /api/people CRM routes.
# ---------------------------------------------------------------------------

def _loopback(port_env, default):
    """http://127.0.0.1:<configured port>. orchestra child_env / orchestra-env.sh export each
    [section] port; an unset key can arrive as "", which means the default. Literal ports here
    sent a changed-port install's traffic to whatever else owned the default port."""
    return f"http://127.0.0.1:{os.environ.get(port_env) or default}"


# The Node API, from the configured [api] host/port (child_env ORCH_API_URL). The People
# passthrough calls it directly; it used to go through the dashboard proxy on a literal 8891,
# an extra hop that broke with a moved [dashboard] port or a dashboard that was down.
API_URL = os.environ.get("ORCH_API_URL") or _loopback("ORCHESTRA_API_PORT", 8888)
API_ORIGIN = API_URL
_PERSON_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,80}$")
_PEOPLE_QUERY_KEYS = ("relationship", "project", "search", "sort", "company_slug")


async def _api_get(path):
    """GET the local Node API. Returns (status, parsed_json). Raises on transport."""
    import aiohttp
    timeout = aiohttp.ClientTimeout(total=8)
    async with aiohttp.ClientSession(timeout=timeout) as s:
        async with s.get(API_ORIGIN + path) as r:
            return r.status, await r.json(content_type=None)


async def handle_people(request):
    if not _authorized(request):
        return _json({"ok": False, "error": "unauthorized"}, status=401)
    from urllib.parse import urlencode
    q = {k: request.query[k] for k in _PEOPLE_QUERY_KEYS if request.query.get(k)}
    path = "/api/people?" + (urlencode(q) if q else "search=")
    try:
        status, body = await _api_get(path)
    except Exception:
        return _json({"ok": False, "error": "crm api unreachable"}, status=503)
    if status != 200 or not isinstance(body, dict):
        return _json({"ok": False, "error": f"crm api {status}"}, status=502)
    return _json({"ok": True, "people": body.get("people") or [],
                  "total": body.get("total", 0)})


async def handle_person_detail(request):
    if not _authorized(request):
        return _json({"ok": False, "error": "unauthorized"}, status=401)
    pid = request.match_info.get("person_id") or ""
    if not _PERSON_ID_RE.match(pid):
        return _json({"ok": False, "error": "bad person id"}, status=400)
    try:
        status, body = await _api_get(f"/api/people/{pid}")
    except Exception:
        return _json({"ok": False, "error": "crm api unreachable"}, status=503)
    if status == 404:
        return _json({"ok": False, "error": "not found"}, status=404)
    if status != 200 or not isinstance(body, dict):
        return _json({"ok": False, "error": f"crm api {status}"}, status=502)
    out = {"ok": True}
    out.update(body)
    return _json(out)


def _deal_value(deal):
    """Best single number for a deal card: monthly if set, else upfront. None -> 0."""
    if not isinstance(deal, dict):
        return 0
    for k in ("monthly", "upfront", "pixel"):
        v = deal.get(k)
        if isinstance(v, (int, float)) and v > 0:
            return int(v)
    return 0


async def handle_pipeline(request):
    if not _authorized(request):
        return _json({"ok": False, "error": "unauthorized"}, status=401)
    stages = {"active": [], "pilot": [], "prospect": []}
    for c in _iter_clients():
        st = c.get("status")
        if st not in stages:
            continue
        val = _deal_value(c.get("deal"))
        stages[st].append({
            "client": c.get("slug"), "name": c.get("name") or c.get("slug"),
            "sub": (c.get("deal") or {}).get("notes") or c.get("service_scope") or "",
            "value": val,
        })
    def block(name, key):
        deals = sorted(stages[key], key=lambda d: -d["value"])
        return {"name": name, "amount": sum(d["value"] for d in deals), "deals": deals}
    out = [block("Active", "active"), block("Pilot", "pilot"), block("Prospect", "prospect")]
    return _json({"ok": True, "total": sum(b["amount"] for b in out), "stages": out})


async def handle_voice_memory(request):
    """GET /voice-memory — Arturo's existing call record (READ-ONLY, additive).
    Serves state/voice-memory.json {recent_transcripts, notes} so the iOS
    Arturo tab opens with the 491-turn relationship history, never day-zero
    (gm correction 2026-08-16; one-identity ruling).

    Arturo writes <data>/state/arturo/voice-memory.json (ARTURO_STATE in arturo-proxy.py). This read
    the old un-namespaced file, which nothing writes any more, so the card's voice line went stale.
    Arturo's file first; the old one only when Arturo's is absent (an install that never moved)."""
    if not _authorized(request):
        return _json({"ok": False, "error": "unauthorized"}, status=401)
    try:
        p = ORCH_DIR / "state" / "arturo" / "voice-memory.json"
        if not p.exists():
            p = ORCH_DIR / "state" / "voice-memory.json"
        d = json.loads(p.read_text()) if p.exists() else {}
        return _json({"ok": True,
                      "recent_transcripts": d.get("recent_transcripts") or [],
                      "notes": d.get("notes") or []})
    except Exception as e:  # noqa: BLE001 — history is enrichment, never a 500
        print(f"[watch_gateway] voice-memory read failed: {e}", file=sys.stderr)
        return _json({"ok": True, "recent_transcripts": [], "notes": []})


def _service_seat_ids() -> set:
    """Registry seats that are never a crash: runtime "service" (a proxy or daemon registered as a seat), or a
    registry status of retired/parked/archived. Empty on any error."""
    reg = _load_json(ORCH_DIR / "registry.json") or {}
    agents = reg.get("agents", {}) if isinstance(reg, dict) else {}
    # Also seats whose own registry status says they are not supposed to run (retired, parked, archived):
    # a dead pane there is expected, not a crash.
    return {k for k, v in agents.items() if isinstance(v, dict)
            and (v.get("runtime") == "service" or v.get("status") in ("retired", "parked", "archived"))} \
        if isinstance(agents, dict) else set()


async def handle_briefing(request):
    """Deltas for the Arturo 'while you were away' card. ?since=<ISO ts> optional.
    Kept, shape unchanged, for shipped apps; the redesigned card will read /away (RFC 0002)."""
    if not _authorized(request):
        return _json({"ok": False, "error": "unauthorized"}, status=401)
    since = request.query.get("since") or ""
    store = ApprovalStore(); store.migrate()
    pending = store.pending_to_notify()
    # A retired card is not an answer: keep it out of "while you were away" (operator ruling 2026-10-10).
    answered = [r for r in store.history(50) if r.get("status") != "retired"]
    if since:
        answered = [r for r in answered if (r.get("answered_at") or "") > since]
    # Use the agents cache (the fleet scan takes ~6s; never block the briefing).
    agents = _agents_cache["data"] or []
    # A crash is a REGISTERED seat: `crashed` (compute_agents already reads long-dead registry relics as
    # offline) or `stopped` in a registered AGENT seat's pane (its agent process is gone). An unregistered
    # `stopped` pane is a service (a proxy, a dashboard, a bare shell), and so is a registered seat whose
    # runtime is "service" (it never runs an agent CLI, so the detector always reads it `stopped`, and it may
    # run outside tmux entirely; its liveness is its declared probe, identity_store/status_reconcile.py).
    # Neither is a crash, whether the scan says `stopped` or `crashed`.
    services = _service_seat_ids()
    crashed = [a["id"] for a in agents
               if a["id"] not in services and not a.get("unregistered") and a["state"] in ("crashed", "stopped")]
    working = sum(1 for a in agents if a["state"] == "working")
    stranded = [{"id": a["id"], "age_s": a.get("stranded_age_s"),
                 "text": (a.get("stranded_text") or "")[:80]}
                for a in agents if a["state"] == "stranded"]
    stalled = [a["id"] for a in agents if a["state"] == "stalled"]
    return _json({"ok": True,
                  "pending": len(pending),
                  "answered_since": [{"id": r["id"], "from_agent": r["from_agent"],
                                      "question": r["question"], "answer": r.get("answer"),
                                      "answered_at": r.get("answered_at")} for r in answered[:10]],
                  "agents_working": working, "agents_crashed": crashed[:10],
                  "agents_stranded": stranded[:10], "agents_stalled": stalled[:10]})


def _away_scan(data: bytes):
    """The product's own secret scanner (agent_file.scan_secrets), with this gateway's token and the device
    token hashes, for everything the away card stores or serves."""
    import agent_file as AF
    return AF.scan_secrets(data, fleet_token=gateway_token() or "", device_hashes=_agent_file_device_hashes())


_AWAY_AGENT_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}")


_AWAY_ZONED_RE = re.compile(r"(?:Z|[+-]\d{2}:?\d{2})$")
AWAY_REPLIES_TIMEOUT_S = 2           # gm 12-02: past it the card says the replies could not be read
# gm msg_440adb90 (12-04): one cold chat parse on a busy API took ~4 s, so a 2 s cap per read said "couldn't read" on
# a chat that had 2 answers. Every replies read of one /away shares this budget instead (the API forwards /away with
# 10 s, the rest of the card needs the remainder); a read starts only with AWAY_REPLIES_MIN_S left.
AWAY_REPLIES_BUDGET_S = 7.0
AWAY_REPLIES_MIN_S = 0.5
# The API forwards GET /away with a 10 s timeout: the card's replies have their 7 s, the tray's own reads (what the card
# did not already read) get what is left of this, so the whole answer stays inside the forward.
AWAY_TOTAL_BUDGET_S = 9.0
# One replies cache for the card, the tray and the fingerprint peek (review #1019 r1 / gm msg_c66596c5), keyed on
# (agent, start second): a tray read reuses a read this fresh; the peek never reads and keeps the last good read of each
# (however old: an expired entry must not flip the fingerprint; review #1019 r2), the cache holding the newest 64.
AWAY_REPLIES_CACHE_S = 30.0
AWAY_REPLIES_PEEK_S = float("inf")
AWAY_REPLIES_CACHE_MAX = 64
_away_replies_cache = {}
_away_replies_cache_lock = _threading.Lock()


def _replies_cache_put(agent, start, body):
    import time as _time
    with _away_replies_cache_lock:
        _away_replies_cache[(agent, int(start))] = (_time.monotonic(), body)
        if len(_away_replies_cache) > AWAY_REPLIES_CACHE_MAX:
            for k in sorted(_away_replies_cache, key=lambda k: _away_replies_cache[k][0])[
                    :len(_away_replies_cache) - AWAY_REPLIES_CACHE_MAX]:
                del _away_replies_cache[k]


def _replies_cache_get(agent, start, max_age):
    import time as _time
    with _away_replies_cache_lock:
        hit = _away_replies_cache.get((agent, int(start)))
    return hit[1] if hit and _time.monotonic() - hit[0] <= max_age else None


def _away_replies_within(deadline, since=None):
    """A replies_fn for one /away: each read gets what is left of the shared budget, None once too little is.
    gm msg_0f4d1e76: an unread or partial read logs one line (agent, since, which read, elapsed) so the next one
    names itself; "look" reads from your last look (since), "action" from your last action."""
    import time as _time
    n = [0]

    def replies(agent, start):
        n[0] += 1
        t0 = _time.monotonic()
        left = deadline - t0
        got = None if left < AWAY_REPLIES_MIN_S else _away_replies(agent, start, timeout=left)
        if got is not None and not got.get("partial"):
            _replies_cache_put(agent, start, got)          # whole reads only: the tray and the peek reuse them
        if got is None or got.get("partial"):
            import away as AW
            log.warning("away replies %s: agent=%s since=%s read=%d(%s) elapsed=%.2fs budget_left=%.2fs",
                        "unread" if got is None else "partial", agent, AW.iso(start), n[0],
                        "look" if since is not None and start == since else "action", _time.monotonic() - t0, left)
        return got
    return replies


def _away_replies(agent, start, timeout=AWAY_REPLIES_TIMEOUT_S):
    """One agent's replies since `start` (epoch) from the API's chat reader (GET /api/agents/<id>/replies, loopback,
    redacted there): the away card's replies come from the same pipeline the chat draws with. None when unreadable.
    Runs on the executor thread with the rest of the card."""
    import urllib.parse
    import urllib.request
    import away as AW
    url = (f"{API_URL}/api/agents/{urllib.parse.quote(agent, safe='')}/replies"
           f"?since={urllib.parse.quote(AW.iso(start))}")
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            body = json.loads(r.read().decode("utf-8", "replace"))
    except Exception:  # noqa: BLE001 -- the card says it could not read them
        return None
    return body if isinstance(body, dict) and body.get("ok") else None


async def handle_away(request):
    """GET /away?anchor=action|screen: the "While you were away" card (RFC 0002, scripts/away.py).
    Read scope. Uses the agents cache, as /briefing does, so it never waits on a fleet scan."""
    if not _authorized(request):
        return _json({"ok": False, "error": "unauthorized"}, status=401)
    import asyncio
    import away as AW
    mode = request.query.get("anchor") or "action"
    if mode not in ("action", "screen"):
        return _json({"ok": False, "error": "anchor must be action or screen"}, status=400)
    # ?agent=<id>: that agent's card (your last action toward it, its own items); absent = the fleet card.
    agent = request.query.get("agent")
    if agent is not None and not _AWAY_AGENT_RE.fullmatch(agent):
        return _json({"ok": False, "error": "agent must be an agent id"}, status=400)
    # ?since=<iso>: count what moved from the client's last-presence time, not your last action (Shaw rule 2).
    since_q = request.query.get("since")
    # With a zone ("Z" or an offset): an unzoned time would be UTC here and local time in a browser's parser.
    since = AW.epoch(since_q) if since_q and len(since_q) <= 64 and _AWAY_ZONED_RE.search(since_q) else None
    if since_q and since is None:
        return _json({"ok": False, "error": "since must be an ISO 8601 time with a zone"}, status=400)
    agents = _agents_cache["data"] or []
    import time as _time
    t0 = _time.monotonic()
    replies_fn = _away_replies_within(t0 + AWAY_REPLIES_BUDGET_S, since)

    def _build():
        store = ApprovalStore(); store.migrate()
        pending = store.pending_to_notify()
        card = AW.build(ORCH_DIR, agents, pending, mode=mode, scan=_away_scan, agent=agent,
                        since=since, replies_fn=replies_fn)
        # The Now tray rides GET /away too (contract now-tray v1: one new key, the same object as GET /away/tray). A
        # tray read: it can open a return. Built after the card: it reuses the card's reads (the shared cache) and reads
        # the rest inside AWAY_TOTAL_BUDGET_S. A tray that fails is null; the card is served as before, never a 500.
        try:
            card["tray"] = _tray_build(agent=agent, replies_fn=_tray_replies_fn(t0 + AWAY_TOTAL_BUDGET_S),
                                       pending=pending, agents=agents)
        except Exception as e:  # noqa: BLE001
            log.warning(f"away: tray failed, served null: {type(e).__name__}: {e}")
            card["tray"] = None
        return card
    return _json(await asyncio.get_event_loop().run_in_executor(None, _build))


# ── The "Now" tray (contract now-tray v1 + addendum + v1.1..v1.4, step 1; scripts/away.py tray) ─────────────────────
# One ranked list for the person, the same on web, phone and watch, with ONE last look, ONE return window and ONE set
# of acts held here. Clients never poll (Shaw 12-02): the fleet-wide fingerprint {version, top_id, count, changed_at}
# rides GET /events (the apps) and GET /agents (the API turns it into its status-stream `tray` event for the web), and
# a client refetches GET /away/tray on it. The fingerprint is kept from every fleet-wide build: a tray read, and a
# background peek (write=False: it never opens a return) when it is older than TRAY_FP_REFRESH_S, kicked by the
# /events and /agents loops that already run.

TRAY_FP_REFRESH_S = 20.0
_tray_fp = {"fp": None, "at": 0.0, "refreshing": False, "peek_at": 0.0}
_tray_fp_lock = _threading.Lock()
_TRAY_PERSON_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:@+-]{0,127}")


def _tray_tz():
    """(zone, label) his snooze presets, decide-by times and why-line clock times are read in
    (limit_event.operator_zone: the location file, state/shaw-location.json)."""
    try:
        import limit_event
        tz, label = limit_event.operator_zone()
        return tz, label
    except Exception:  # noqa: BLE001 -- an unreadable location is UTC, never a failed tray
        return "UTC", "UTC"


def _tray_replies_fn(reads_until=None, max_age=AWAY_REPLIES_CACHE_S):
    """A tray's replies_fn: the shared cache first (a read no older than max_age), then, when reads_until (monotonic)
    is given, a read of its own inside it (which fills the cache). reads_until None: the cache only, never a read."""
    inner = _away_replies_within(reads_until) if reads_until is not None else None

    def replies(agent, start):
        hit = _replies_cache_get(agent, start, max_age)
        if hit is not None:
            return hit
        return inner(agent, start) if inner is not None else None
    return replies


def _tray_key(fp):
    """What a fingerprint change is: the top item, the count, or the "Cards waiting (N)" number (review #1023 r1: the
    fold is off the count but its title must not go stale)."""
    return (fp["top_id"], fp["count"], fp.get("card_fold", 0)) if fp else None


def _tray_fp_note(tray):
    """Keep the fleet-wide fingerprint; changed_at moves only when the top item, the count or the card fold's number
    does."""
    import away as AW
    import time as _time
    fp = AW.fingerprint(tray)
    with _tray_fp_lock:
        cur = _tray_fp["fp"]
        if cur is None or _tray_key(cur) != _tray_key(fp):
            _tray_fp["fp"] = dict(fp, changed_at=tray.get("now"))
        _tray_fp["at"] = _time.time()
        return dict(_tray_fp["fp"])


def _tray_build(agent=None, *, write=True, replies_fn=None, pending=None, agents=None, card_reads=True):
    """The tray object (sync: run it in the executor). A fleet-wide build (agent None) also refreshes the fingerprint.
    `card_reads` False (the peek): the card rule takes its chat evidence from away's own cache, the one every real
    read refreshes, so the peek and a real read always agree (review #1023 r1)."""
    import away as AW
    import time as _time
    if pending is None:
        store = ApprovalStore(); store.migrate()
        pending = store.pending_to_notify()
    if replies_fn is None:
        replies_fn = _tray_replies_fn(_time.monotonic() + AWAY_REPLIES_BUDGET_S)
    gate_holds, hold_state_fn = _sup_hold_states()
    tz, label = _tray_tz()
    tray = AW.tray(ORCH_DIR, (_agents_cache["data"] or []) if agents is None else agents, pending, scan=_away_scan,
                   agent=agent, replies_fn=replies_fn, tz=tz, tz_label=label, write=write, gate_holds=gate_holds,
                   hold_state_fn=hold_state_fn, card_reads=card_reads, briefs=_tray_briefs())
    if agent is None:
        _tray_fp_note(tray)
    return tray


def _tray_briefs():
    """intake-dev's accountability.briefs (person briefs, contract v1.6), imported lazily, or None: not installed yet,
    failing to import, missing ranked/get/seen, or ORCHESTRA_TRAY_BRIEFS=0 (scripts/conftest.py sets it, so no test
    reads the live register: a test that wants briefs hands in its own). None is the v1.5 tray exactly (no person
    rows, no job-card fold) and GET /brief answers 404."""
    if os.environ.get("ORCHESTRA_TRAY_BRIEFS", "1") == "0":
        return None
    try:
        # `accountability.*`, as the modules import each other (scripts/ is on sys.path): one module copy, not two
        from accountability import briefs
    except Exception:  # noqa: BLE001 -- absent (main before PR #1024) or broken: the v1.5 tray
        return None
    return briefs if all(callable(getattr(briefs, n, None)) for n in ("ranked", "get", "seen")) else None


def _tray_fp_background() -> bool:
    """The background peek is on unless ORCHESTRA_TRAY_FP_BACKGROUND=0 (scripts/conftest.py sets it for every test
    that does not ask for it, so no /agents or /events test builds a tray off the request path)."""
    return os.environ.get("ORCHESTRA_TRAY_FP_BACKGROUND", "1") != "0"


def _tray_fp_refresh():
    try:
        # The peek never reads a chat: it takes the replies the card and tray reads left in the cache.
        _tray_build(write=False, replies_fn=_tray_replies_fn(None, AWAY_REPLIES_PEEK_S), card_reads=False)
    except Exception as e:  # noqa: BLE001 -- a failed peek keeps the last fingerprint
        log.warning(f"tray fingerprint: {type(e).__name__}: {e}")
    finally:
        _tray_fp["refreshing"] = False


def _tray_fp_stale():
    """Ask the next /events or /agents tick for a fresh peek (after an act, a look, or a card change)."""
    _tray_fp["at"] = 0.0


#: Who is listening for the fingerprint: open GET /events streams (the apps), and the API's status-stream poll while it
#: has clients (it sends X-Tray-Listeners: 1 on its GET /agents). With neither, no peek runs: the API's 1 s /agents
#: poll alone never keeps it going (gm msg_c66596c5). A client refetches GET /away/tray when it connects or reconnects,
#: so a fingerprint missed while nobody listened costs nothing.
_events_listeners = {"n": 0}
_tray_stream_seen = {"at": 0.0}
TRAY_STREAM_LISTENER_S = 5.0
TRAY_FP_MIN_GAP_S = 5.0          # at most one peek this often, however many acts, looks and card changes ask


def _tray_has_listeners() -> bool:
    import time as _time
    return _events_listeners["n"] > 0 or _time.time() - _tray_stream_seen["at"] < TRAY_STREAM_LISTENER_S


def _tray_fp_current():
    """The fleet-wide fingerprint now (None before the first build). On demand: a peek starts only while someone
    listens (_tray_has_listeners), when the fingerprint is older than TRAY_FP_REFRESH_S (or was marked stale), and no
    sooner than TRAY_FP_MIN_GAP_S after the last one."""
    import asyncio
    import time as _time
    now = _time.time()
    if (_tray_fp_background() and _tray_has_listeners() and not _tray_fp["refreshing"]
            and now - _tray_fp["at"] > TRAY_FP_REFRESH_S and now - _tray_fp.get("peek_at", 0.0) >= TRAY_FP_MIN_GAP_S):
        _tray_fp["refreshing"] = True
        _tray_fp["peek_at"] = now
        try:
            asyncio.get_event_loop().run_in_executor(None, _tray_fp_refresh)
        except RuntimeError:
            _tray_fp["refreshing"] = False
    fp = _tray_fp["fp"]
    return dict(fp) if fp else None


def _tray_agent_query(request):
    """(seat | None, error | None) from ?agent= (the same ids GET /away takes)."""
    agent = request.query.get("agent")
    if agent is not None and not _AWAY_AGENT_RE.fullmatch(agent):
        return None, "agent must be an agent id"
    return agent, None


async def handle_away_tray(request):
    """GET /away/tray[?agent=<seat>]: the tray object alone (the same one GET /away carries as `tray`). A tray read:
    when he has been away min_away_s since the last look, it opens a return (v1.1)."""
    import asyncio
    if not _authorized(request):
        return _json({"ok": False, "error": "unauthorized"}, status=401)
    agent, err = _tray_agent_query(request)
    if err:
        return _json({"ok": False, "error": err}, status=400)
    tray = await asyncio.get_event_loop().run_in_executor(None, lambda: _tray_build(agent=agent))
    return _json({"ok": True, **tray})


async def handle_away_look(request):
    """GET /away/look -> {ok, last_look, device}. POST /away/look {reason} -> {ok, last_look, device}: "I looked now",
    ONE last look across web, phone and watch. reason: foreground | tray_open (keep an open return) or send | chat |
    close (close it); default foreground. The device is the caller's token ("<id>:<label>", None for the fleet
    bearer), never the body; the surface is the X-Surface header, a hint only."""
    import asyncio
    import away as AW
    if not _authorized(request):
        return _json({"ok": False, "error": "unauthorized"}, status=401)
    if request.method == "GET":
        return _json({"ok": True, **AW.get_look(ORCH_DIR)})
    try:
        data = await request.json()
    except Exception:
        data = {}
    if not isinstance(data, dict):
        return _json({"ok": False, "error": "bad json"}, status=400)
    reason = data.get("reason") or "foreground"
    if reason not in AW.LOOK_REASONS:
        return _json({"ok": False, "error": "reason must be one of " + " | ".join(AW.LOOK_REASONS)}, status=400)
    device = _answer_device(request)
    surface = AW.norm_surface(request.headers.get("X-Surface")) if request.headers.get("X-Surface") else None
    try:
        got = await asyncio.get_event_loop().run_in_executor(
            None, lambda: AW.record_look(ORCH_DIR, reason, device=device, surface=surface))
    except OSError as e:
        return _json({"ok": False, "error": f"write failed: {e}"}, status=500)
    _tray_fp_stale()
    return _json({"ok": True, **got})


async def handle_away_tray_act(request):
    """POST /away/tray/act {item_id, action, until?, reason?} -> {ok, item_id, state}; state "gone" when the item has
    left the tray (nothing stored: the client drops it), 404 for a malformed id or unknown type. Held here, so one act hides
    (or snoozes) the item on every device and in every scope. accept_offer needs `message` (it hands work to an
    agent), checked here, never granted by the route's `read`."""
    import asyncio
    import away as AW
    from scripts.device_tokens import scopes_allow
    if not _authorized(request):
        return _json({"ok": False, "error": "unauthorized"}, status=401)
    try:
        data = await request.json()
    except Exception:
        return _json({"ok": False, "error": "bad json"}, status=400)
    if not isinstance(data, dict):
        return _json({"ok": False, "error": "bad json"}, status=400)
    action = data.get("action")
    if action == "accept_offer":
        resolved, principal = _resolved_principal(request)
        if not resolved:
            principal = resolve_principal(request)
        if not (principal and scopes_allow(principal.get("scopes") or [], "message")):
            return _json({"ok": False, "error": "forbidden", "needed_scope": "message"}, status=403)
    device = _answer_device(request)
    tz, _label = _tray_tz()

    def _act():
        # An id the tray's sources no longer produce answers "gone" and stores nothing (register rows, meetings and a
        # reply item whose replies are not cached are taken); an act whose item is still present is never pruned; a
        # down fold's act is stored on each of its episodes too (away.record_act present / expand).
        expand = {}
        present = _tray_item_ids(expand)
        return AW.record_act(ORCH_DIR, data.get("item_id"), action, until=data.get("until"),
                             reason=data.get("reason"), device=device, tz=tz, present=present, expand=expand)
    try:
        got = await asyncio.get_event_loop().run_in_executor(None, _act)
    except AW.UnknownItem as e:
        # Malformed, or no such item type. A well-formed id no longer in the tray answers 200 state "gone" (drop it).
        return _json({"ok": False, "error": str(e)}, status=404)
    except ValueError as e:
        return _json({"ok": False, "error": str(e)}, status=400)
    except OSError as e:
        return _json({"ok": False, "error": f"write failed: {e}"}, status=500)
    _tray_fp_stale()
    out = {"ok": True, "item_id": got["item_id"], "state": got["state"]}
    if got.get("until"):
        out["until"] = got["until"]
    return _json(out)


def _tray_item_ids(expand=None):
    """The ids an act may name now (away.item_ids over the fleet, from the cached replies: no chat read).
    TODO(step 2): pass the meeting / obligation / backlog items as extra_items once they are built (meetings are
    taken meanwhile through away.OPEN_ACT_TYPES)."""
    import away as AW
    store = ApprovalStore(); store.migrate()
    gate_holds, hold_state_fn = _sup_hold_states()
    return AW.item_ids(ORCH_DIR, _agents_cache["data"] or [], store.pending_to_notify(), scan=_away_scan,
                       replies_fn=_tray_replies_fn(None, AWAY_REPLIES_PEEK_S), tz=_tray_tz()[0],
                       gate_holds=gate_holds, hold_state_fn=hold_state_fn, expand=expand, briefs=_tray_briefs())


async def handle_away_tray_person(request):
    """GET /away/tray/person/<person_id>: that person's full ranked list (what a person_more item folded), same Item
    shape. Opens no return."""
    import asyncio
    import away as AW
    import time as _time
    if not _authorized(request):
        return _json({"ok": False, "error": "unauthorized"}, status=401)
    pid = request.match_info.get("person_id") or ""
    if not _TRAY_PERSON_RE.fullmatch(pid):
        return _json({"ok": False, "error": "person_id must be a person id"}, status=400)
    agents = _agents_cache["data"] or []

    def _build():
        store = ApprovalStore(); store.migrate()
        gate_holds, hold_state_fn = _sup_hold_states()
        tz, label = _tray_tz()
        return AW.person_items(ORCH_DIR, agents, store.pending_to_notify(), pid, scan=_away_scan,
                               replies_fn=_tray_replies_fn(_time.monotonic() + AWAY_REPLIES_BUDGET_S),
                               tz=tz, tz_label=label, gate_holds=gate_holds, hold_state_fn=hold_state_fn,
                               briefs=_tray_briefs())
    items = await asyncio.get_event_loop().run_in_executor(None, _build)
    return _json({"ok": True, "person_id": pid, "count": len(items), "items": items})


async def handle_away_tray_backlog(request):
    """GET /away/tray/backlog?offset=&limit=: the old-backlog triage list, grouped by person (v1.2). Step 1 serves the
    empty list: intake-dev's register feeds it in step 2."""
    import away as AW
    if not _authorized(request):
        return _json({"ok": False, "error": "unauthorized"}, status=401)
    try:
        offset = int(request.query.get("offset") or 0)
        limit = int(request.query.get("limit") or 5)
    except ValueError:
        return _json({"ok": False, "error": "offset and limit must be integers"}, status=400)
    if offset < 0 or not 1 <= limit <= 50:
        return _json({"ok": False, "error": "offset must be >= 0 and limit 1..50"}, status=400)
    return _json({"ok": True, **AW.backlog_page(offset, limit)})


# ── Person briefs (contract now-tray v1.6; intake-dev's accountability.briefs, schema locked msg_424a0bab) ──────────
# GET /brief/<person_key>: the person's brief, read-only (briefs.get resolves any spelling of the key, an alias or the
# tray's "-" form included). POST /brief/<person_key>/seen: the client sends it when the brief is actually OPENED
# (never on a prefetch): briefs.seen stamps last_seen_by_shaw_at, refreshes that one person and returns the brief.
# Same auth and scope as the tray (read). With no briefs module (main before PR #1024, or one that fails): 404.

#: Any spelling of a person: letters (any script), digits, spaces and a few name marks; never a slash or a control.
_BRIEF_KEY_RE = re.compile(r"[^\W_][\w .'@+,-]{0,127}")


async def _brief_call(request, method):
    import asyncio
    if not _authorized(request):
        return _json({"ok": False, "error": "unauthorized"}, status=401)
    key = request.match_info.get("person_key") or ""
    if not _BRIEF_KEY_RE.fullmatch(key):
        return _json({"ok": False, "error": "person_key must be a person's name or key"}, status=400)
    briefs = _tray_briefs()
    if briefs is None:
        return _json({"ok": False, "error": "person briefs are not available"}, status=404)

    def _call():
        return getattr(briefs, method)(key)
    try:
        brief = await asyncio.get_event_loop().run_in_executor(None, _call)
    except Exception as e:  # noqa: BLE001 -- the register failing is "not available", never a 500
        log.warning(f"brief {method}: {type(e).__name__}: {e}")
        return _json({"ok": False, "error": "person briefs are not available"}, status=404)
    if not isinstance(brief, dict):
        return _json({"ok": False, "error": "no brief for that person"}, status=404)
    if method == "seen":
        import away as AW
        AW.ranked_cache_clear()     # a refreshed brief can change its person row's headline: the next build reads it
        _tray_fp_stale()
    return _json({"ok": True, **brief})


async def handle_brief(request):
    """GET /brief/<person_key> -> {ok, ...brief}; 404 {ok: false, error} when there is none or no briefs module."""
    return await _brief_call(request, "get")


async def handle_brief_seen(request):
    """POST /brief/<person_key>/seen -> {ok, ...brief} with last_seen_by_shaw_at stamped; 404 as GET."""
    return await _brief_call(request, "seen")


# ---------------------------------------------------------------------------
# P2: verified-injection chat engine (the operator-approved interim path 2026-08-09 —
# the old message-router was slow/brittle/duplicative; this path must be
# (a) verified-submit, (b) single-delivery, (c) never interrupt a mid-turn
# agent). Arturo == the "gm" session; per-agent chat targets any agent session.
# The detector-state gate (only inject when the pane is a Claude prompt at
# "idle"/"waiting") inherently protects service panes (python procs -> stopped).
# ---------------------------------------------------------------------------

INJECT_INGEST_WAIT_S = float(os.environ.get("WATCH_GATEWAY_INGEST_WAIT", "1.0"))
INJECTABLE_STATES = {"idle"}          # never stopped/crashed/offline, never a menu
# Operator P1 2026-10-06 (gm ruling msg_627b54e3, with orchestraos-builder msg_57b0fe6f): the send
# gate turns on COMPOSER-ACCEPTS-INPUT, not on state=working. Claude Code QUEUES input mid-turn
# natively and consumes it at turn end, so refusing a working pane invented a problem the CLI
# does not have — the operator could not message a seat that was running a subagent, while typing the
# same text into that pane by hand worked fine.
# The gate is now three facts about the SCREEN, none of them about being busy:
#   1. a prompt box is PRESENT (there is a composer to queue into), AND
#   2. no pending menu/permission prompt (those REPLACE the composer and need the operator), AND
#   3. the pane is ALIVE (stopped/crashed/offline panes are refused by the state gate below).
# The operator's own unsubmitted typed text stays sacred, mid-turn included.
MID_TURN_STATES = {"working", "thinking"}

# gm RULING 2026-10-07 (msg_1e8a5f91, on orchestraos-builder msg_bd9bd202): `stalled` JOINS the
# mid-turn set. It is not a dead state — agent-status.py derives it FROM working by a timer
# (`STALL_S = 600`: working + an unchanged screen + no hook events for ten minutes), so it is a
# live process sitting at a prompt where the CLI queues input natively, exactly like `working`.
#
# It was grouped with stopped/crashed/offline below, which is the sibling-of-a-fixed-class miss:
# the gate was opened for working/thinking under gm msg_627b54e3 because refusing a working pane
# "invented a problem the CLI does not have", and the state DERIVED from working by a 600 s timer
# was not opened with it. Refusing it recreated the unreachable-seat P1 on exactly the seats most
# likely to need a nudge, AND the web composer already promised the operator it would be queued —
# so web and gateway disagreed, which is how ios-watch-dev found it.
#
# Kept as its OWN set rather than folded into MID_TURN_STATES, because the two are not the same
# claim: mid-turn means a turn is running, stalled means we have not seen one move for 600 s. The
# answer carries `state` either way, so a client can say "queued — the agent looks stalled"
# instead of implying a normal turn end.
STALLED_STATES = {"stalled"}

#: Runtimes PROVEN to queue a message typed during a turn and run it at the turn's end: Claude Code
#: (above), and Codex (Enter into a working Codex pane queues to the next tool boundary: verified,
#: message-router.py codex_pane_is_busy). A mid-turn or stalled pane of any other runtime (Gemini,
#: Grok, one the detector cannot name) is refused as before until the same is shown for it.
MID_TURN_QUEUE_RUNTIMES = {"claude", "codex"}


def _pane_shows_active_turn(pane_text: str) -> bool:
    """True if the VISIBLE screen shows a live turn (spinner glyph + esc hint).

    A spinner glyph with the esc hint (audit F1), plus a bare "esc to interrupt"/"esc to cancel"
    anywhere: that fallback can read QUOTED output as a turn, which only ever makes the submit
    witness stricter. Anything that must not refuse on quoted output reads _turn_above_composer.
    """
    for ln in (pane_text or "").splitlines():
        if ln.strip()[:1] in "✻✽✶✳✢✺✹✸✷⚹·*+⣾⣽⣻⢿⡿⣟⣯⣷●▸" and (
                "esc to interrupt" in ln or "esc to cancel" in ln
                or any(c in ln for c in "⣾⣽⣻⢿⡿⣟⣯⣷")):
            return True
        if "esc to cancel" in ln or "esc to interrupt" in ln:
            return True
        if _SPINNER_TIMED_RE.match(ln.rstrip()):
            return True
    return False


def _pane_has_composer(pane_text: str) -> bool:
    """True if a prompt box is on the VISIBLE screen — i.e. the composer accepts input.

    This is the positive half of the new gate. A menu/permission prompt REPLACES the composer,
    and a dead pane has none, so the same check covers both refusals without asking what the
    agent is busy doing."""
    # Only the BOTTOM-MOST prompt line can be the live composer (submitted messages in scrollback
    # also start with a prompt glyph); when that line is a selected menu row, there is none.
    prompts = [ln for ln in (pane_text or "").splitlines() if _is_prompt_line(ln)]
    return bool(prompts) and not _MENU_ROW_RE.match(prompts[-1])


def _turn_above_composer(pane_text: str) -> bool:
    """A live turn drawn right above the input box (where the CLI draws its spinner), not anywhere
    on screen: agent OUTPUT higher up that merely quotes "esc to interrupt" must not make an idle
    agent look busy. For idle_only; the submit witness keeps the whole-screen read, where a false
    'already running' can only make it stricter."""
    rows = (pane_text or "").splitlines()
    idx = [i for i, ln in enumerate(rows) if _is_prompt_line(ln)]
    if not idx:
        return _pane_shows_active_turn(pane_text)
    # GLYPH-ANCHORED at COLUMN 0, no bare-phrase fallback: the CLI draws its spinner line from the
    # first column (measured on a live Claude pane: "* Fermenting… (1h 14m 31s · ↓ 78.0k tokens ·
    # …)", which carries no esc hint at all), while quoted output is indented or starts otherwise.
    # TWO windows: the six rows right above the prompt (the plain layout), and the FIRST column-0 row
    # above the prompt once blank rows, the rule line and indented rows are skipped. Measured on Claude
    # Code 2.1.284 with a todo list in progress: "✻ alpha… (51s · ↓ 2.0k tokens)" sits NINE rows above
    # the prompt, over five indented todo rows, a "… +2 pending" row, a blank row and the rule; the
    # spinner label is the todo item (no gerund) and no "esc to interrupt" appears anywhere on screen.
    for ln in rows[max(0, idx[-1] - 6):idx[-1]]:
        if _is_spinner_row(_strip_ansi(ln).rstrip()):
            return True
    for ln in reversed(rows[:idx[-1]]):
        t = _strip_ansi(ln).rstrip()
        if not t.strip() or set(t.strip()) <= set("─━═-") or t[:1].isspace():
            continue
        return _is_spinner_row(t)
    return False


def _is_spinner_row(t: str) -> bool:
    """A spinner row as the CLIs draw one at column 0: glyph + esc hint, a braille frame, a capitalised gerund
    with an ellipsis, or ANY label with an ellipsis followed by the elapsed-time suffix "(51s ·", "(1m 4s ·",
    "(1h 14m 31s ·" (the todo-list spinner "✻ alpha… (51s · ↓ 2.0k tokens)", measured 2026-11-25)."""
    return bool(t[:1] in _SPINNER_GLYPHS and ("esc to interrupt" in t or "esc to cancel" in t
                                              or any(c in t for c in "⣾⣽⣻⢿⡿⣟⣯⣷")
                                              or _SPINNER_GERUND_RE.match(t)
                                              or _SPINNER_TIMED_RE.match(t)))


_SPINNER_GLYPHS = "✻✽✶✳✢✺✹✸✷⚹·*+⣾⣽⣻⢿⡿⣟⣯⣷●▸◦•"
#: The detector's spinner shape (agent-status.py _SPINNER_LINE_RE): a glyph, then a capitalised
#: gerund ending in an ellipsis ("✻ Sautéing…", "* Fermenting…", Codex "• Working").
_SPINNER_GERUND_RE = re.compile(r"^[" + re.escape(_SPINNER_GLYPHS) + r"]\s*[A-Z][a-zà-ÿ]+ing\S*(…|\.\.\.|\s*\()")
#: The same glyph, any label, an ellipsis, then the CLI's elapsed-time suffix: "✻ alpha… (51s · ↓ 2.0k tokens)",
#: "(1m 4s)", "(1h 14m 31s · …". The time group must be followed by " ·" or ")": a reply bullet such as
#: "● Retrying... (30s backoff)" is not a spinner.
_SPINNER_TIMED_RE = re.compile(r"^[" + re.escape(_SPINNER_GLYPHS) + r"]\s*\S.*?(…|\.\.\.)\s*\((\d+h\s*)?(\d+m\s*)?\d+s\s*(·|\))")


def _bottom_composer_rows(pane_text: str) -> str:
    """The bottom-most prompt line plus the rows under it up to a rule line (a draft or our own
    text wrapped across rows), joined; '' when no prompt line is on screen."""
    rows = (pane_text or "").splitlines()
    idx = [i for i, ln in enumerate(rows) if _is_prompt_line(ln)]
    if not idx:
        return ""
    out = [rows[idx[-1]]]
    for row in rows[idx[-1] + 1:]:
        t = row.replace("\xa0", " ").strip()
        if t and set(t) <= set("─━-═"):
            break
        if t:
            out.append(t)
    return " ".join(out)


#: A menu's SELECTED option renders with a prompt glyph ("❯ 1. Yes", "> 1. Yes", Codex "› 1. ..."),
#: which _is_prompt_line takes for a composer. Such a row is never counted as one, so a menu that
#: came up after the detector's last read (its pending_menu flag stale or absent) is still refused,
#: force included. The shapes are exactly the ones the detector's menu parser reads
#: (agent-status.py _MENU_OPT_RE, _CODEX_SELECTOR_RE; pinned by a test): a menu drawn any other way
#: is invisible to pending_menu as well. A draft that itself starts "1. " is refused: the safe side.
_MENU_ROW_RE = re.compile(r"^\s*[❯›\u203a>]\s*\d+\.\s")


def _typed_on_prompt_line(pre_raw: str):
    """The operator's TYPED text on the live composer line (dim ghosts excluded), '' when none,
    None when no prompt line is on screen. Reads the bottom-most prompt line itself with
    composer_state's line reader, NOT the whole-screen classifier: that one reads any screen with a
    working marker as 'submitted' and reports no typed text, which mid-turn (now a state we type
    into) would let a send paste over a draft the operator is typing."""
    from scripts.composer_state import classify_input_line, _infer_runtime, PROMPT_SIGNATURES
    raw_lines = (pre_raw or "").splitlines()
    stripped = [_strip_ansi(ln) for ln in raw_lines]
    # The whole input box first: the detector's box finder reads every wrapped row of a draft
    # (each with the same SGR rule), so a draft whose first row is empty is still seen.
    find_chrome = getattr(_agent_status(), "_find_chrome", None)
    if callable(find_chrome):
        try:
            chrome = find_chrome(stripped, raw_lines)
        except Exception:  # noqa: BLE001 — the box finder only; fall back to the prompt line
            chrome = None
        if chrome and isinstance(chrome.get("composer_text"), str):
            return chrome["composer_text"].strip()
    idx = [i for i, ln in enumerate(stripped) if _is_prompt_line(ln)]
    if not idx:
        return None
    i = idx[-1]
    rt = _infer_runtime(pre_raw) or "claude"
    state, typed = classify_input_line(raw_lines[i], PROMPT_SIGNATURES.get(rt))
    if state == "unknown":     # the line has no prompt glyph this runtime's reader knows: say what it shows
        typed = stripped[i].strip().lstrip("❯>›\u203a").strip()
    elif state != "typed":
        typed = ""
    # No box found: rows under the prompt line up to a rule are the draft's wrapped rows. Any text
    # there counts as typed (a dim ghost there would also refuse: the safe side).
    more = []
    for row in stripped[i + 1:]:
        t = row.replace("\xa0", " ").strip()
        if t and set(t) <= set("─━-═"):
            break
        if t:
            more.append(t)
    return " ".join([typed] + more).strip() if (typed or more) else ""


def _tmux(*args, timeout=5):
    import subprocess
    return subprocess.run(["tmux", *args], capture_output=True, text=True, timeout=timeout)


def _st(session):
    """A tmux target that matches this session NAME EXACTLY (gm P1, 2026-10-06).

    `-t NAME` resolves exact-first, then by PREFIX, then fnmatch. So while the root session
    exists the bare name is correct — and the moment it does NOT, every read and every
    KEYSTROKE aimed at NAME lands in NAME-gN: the green. That window is real and routine; it is
    the husk-killed-before-rename gap during a blue/green swap.
    PROVEN LIVE before the fix, with only `obg75prefix-g9` alive and no `obg75prefix`:
      _capture_pane("obg75prefix")                    -> "I AM THE GREEN PANE"
      _tmux("send-keys","-t","obg75prefix","-l",...)  -> landed in the GREEN's pane, rc 0
    A refused send is recoverable; a keystroke typed into the wrong agent is not.

    ⚠ THE TRAILING COLON IS LOAD-BEARING, AND '=NAME' ALONE IS A TRAP THAT LOOKS LIKE A FIX.
    For a PANE target (capture-pane, send-keys) this tmux parses a bare '=NAME' as a pane NAME
    and fails for EVERY session, present or absent:
        capture-pane -t '=watch-gateway'   -> can't find pane: =watch-gateway   (session LIVE)
        capture-pane -t '=obg75prefix-g9'  -> can't find pane                   (session LIVE)
    I shipped exactly that for a few minutes and read its blanket failure as "the leak is
    closed" — a false negative that would have blinded every capture and silenced every
    keystroke in this gateway had it reached a restart. The colon makes the session component
    exact-matched instead, MEASURED in all four directions:
        '=NAME:'  on a live session        -> reads it / the keystroke lands
        '=NAME:'  with only NAME-gN alive   -> "can't find session", nothing lands
        'NAME:'   with only NAME-gN alive   -> reads the GREEN  (so '=' is what closes it)
    `list-panes -t '=NAME'` (a SESSION target) does accept the bare form, which is what the one
    list-panes call here uses.
    """
    s = str(session or "")
    if s.startswith("="):
        return s if ":" in s else f"{s}:"
    return f"={s}" if ":" in s else f"={s}:"


def _capture_pane(session, lines=60, ansi=False):
    """lines>0 includes scrollback (content reads); lines=0 = visible screen
    ONLY — required for any liveness/guard check, because old spinner frames
    ('esc to interrupt') persist in scrollback after a turn ends."""
    args = ["capture-pane", "-t", _st(session), "-p"]
    if lines > 0:
        args += ["-S", f"-{lines}"]
    if ansi:
        args.insert(3, "-e")
    r = _tmux(*args)
    return r.stdout if r.returncode == 0 else None


def _strip_ansi(text):
    import re
    return re.sub(r"\033\[[0-9;]*m", "", text or "")


# ---------------------------------------------------------------------------
# Per-session send mutex (ghost-suggestion spec §3b.6 / F3). Serializes the
# gateway's own keystroke bursts to a given pane so /agent-suggest's two-phase
# Tab->Enter can't interleave with /agent-message or /agent-key. Cross-process
# writers (the message-router cron, the idle-stall-watchdog nudge) are OUT of
# scope by design — the /agent-suggest phase-B re-capture verify catches a
# pre-Enter interleave from them; the rest is accepted residual (spec §3b.6).
# ---------------------------------------------------------------------------
import threading as _threading

_SEND_LOCKS_GUARD = _threading.Lock()
_SEND_LOCKS: dict = {}


#: Cross-process pane lock wait (pane_lock.py, gm msg_2291dee3). Taken only on executor threads.
PANE_LOCK_WAIT_S = float(os.environ.get("WATCH_GATEWAY_PANE_LOCK_WAIT_S", "8.0"))


def _send_lock_wait_s(raw, default=2.0):
    """How long a send waits for the in-process send lock (a /agent-key, a menu walk or another send on the same pane
    holds it). A bad value never stops the boot; 0.1 s floor, PANE_LOCK_WAIT_S cap."""
    try:
        v = float(raw)
    except (TypeError, ValueError):
        return default
    if v != v:          # NaN
        return default
    return min(PANE_LOCK_WAIT_S, max(0.1, v))


#: The send-lock wait of verified_inject (gm msg_d7779899): it used to wait with no limit, under the pane lock, while
#: the chat gives up at 15 s. Past it the answer is busy (a person's send is held for the boundary) and nothing is typed.
#: NOT in the interrupt's lock budget below: the wait happens before any sleep, and the holder is an in-process key or
#: menu burst, so a cross-process sender behind this pane lock may wait up to this much longer and get its usual busy.
SEND_LOCK_WAIT_S = _send_lock_wait_s(os.environ.get("WATCH_GATEWAY_SEND_LOCK_WAIT_S", "2.0"))


from contextlib import contextmanager as _contextmanager


@_contextmanager
def _pane_guard(session):
    """The CROSS-PROCESS half of the send lock (the threading lock below is in-process only).
    Yields True when held, False when another typer (router, approval_resume, nudge) kept the pane
    past PANE_LOCK_WAIT_S. Never on the event loop: every caller runs in an executor thread."""
    cm = pane_lock.pane_lock(session, wait_s=PANE_LOCK_WAIT_S)
    try:
        cm.__enter__()
    except pane_lock.PaneBusy:
        yield False
        return
    try:
        yield True
    finally:
        cm.__exit__(None, None, None)


def _session_send_lock(session):
    """Return the per-session send lock, creating it once (thread-safe)."""
    with _SEND_LOCKS_GUARD:
        lk = _SEND_LOCKS.get(session)
        if lk is None:
            lk = _SEND_LOCKS[session] = _threading.Lock()
        return lk


@_contextmanager
def _send_lock_held(session):
    """The per-session send lock, waited for at most SEND_LOCK_WAIT_S. Yields True when held, False when another
    sender kept it longer (nothing may be typed then). A stand-in with no acquire (tests) is entered as before."""
    lk = _session_send_lock(session)
    if not callable(getattr(lk, "acquire", None)):
        with lk:
            yield True
        return
    if not lk.acquire(timeout=SEND_LOCK_WAIT_S):
        yield False
        return
    try:
        yield True
    finally:
        lk.release()


#: What a send answers when another send to the same pane kept the send lock past SEND_LOCK_WAIT_S.
SEND_LOCK_BUSY_WORDS = "another send to this pane is still in progress; nothing was typed"


# Session-killing slash-commands that must NEVER ride a message inject into an
# agent's TUI (2026-08-11 incident: a bare "/exit" reached gm's composer —
# likely a stale app-queue flush — and gracefully killed the session mid-turn).
# the operator ruling (same night): BLOCKLIST, not a blanket slash guard — /compact,
# /clear, /model etc. are legitimate operator actions from chat; only the
# session-enders are refused. /quit is /exit's alias — same kill, same block.
_SLASH_CMD_RE = re.compile(r"^\s*/(exit|quit)\b", re.IGNORECASE)


def _slash_lead(line: str) -> str:
    """A line as a terminal would read it: NFKC (fullwidth U+FF0F becomes "/"), then Unicode format characters
    (category Cf: BOM, ZWSP, ZWNJ, ZWJ, WJ, bidi marks) and whitespace (NBSP, ideographic space included) removed
    at BOTH ends: a trailing BOM is not whitespace to Python, but a CLI that trims its input reads "/exit\ufeff"
    as /exit. Only for the CHECK: the text that is sent is never changed."""
    import unicodedata
    t = unicodedata.normalize("NFKC", line or "")
    i, j = 0, len(t)
    while i < j and (t[i].isspace() or unicodedata.category(t[i]) == "Cf"):
        i += 1
    while j > i and (t[j - 1].isspace() or unicodedata.category(t[j - 1]) == "Cf"):
        j -= 1
    return t[i:j]


#: A slash COMMAND as a CLI reads one: "/" + a command name (built-in, skill or plugin:skill), then a space or the
#: end of the line. A path with two or more segments ("/home/<you>/x", "/tmp/agent-msg-...") has a second "/" in
#: its first word, so it is text, never a command (gm msg_1cf0ff32: agent mail is full of lines that start with a
#: path). A ONE-WORD line such as "/tmp", "/README.md" or "/api is down" does read as a command here, as it would at
#: the prompt: the cost is a refusal (409) instead of a hold for a person's send that starts that way, never a wrong
#: keystroke.
#: The name ends at whitespace, the end of the line, or punctuation ("/clear." is still /clear to a CLI that trims);
#: a following "/" makes it a path, never a command.
_SLASH_TOKEN_RE = re.compile(r"^/[A-Za-z][\w:-]*(?=$|[^\w:/-])")


def _normalised_lines(text: str) -> list:
    return [_slash_lead(x) for x in (text or "").splitlines() or [""]]


def _slash_lines(text: str) -> list:
    """Every line of `text` that reads as a slash command once invisible prefixes and suffixes are gone."""
    return [ln for ln in _normalised_lines(text) if _SLASH_TOKEN_RE.match(ln)]


def _ends_session(text: str) -> bool:
    """True when ANY line, normalised, is /exit or /quit (the session-ender rule _SLASH_CMD_RE: "/exit.", "/quit!",
    "/exit/x" and "/exit" + an invisible suffix all count): refused outright, never typed, never held."""
    return any(_SLASH_CMD_RE.match(ln) for ln in _normalised_lines(text))


# --- chip-dodge (task #16, gm msg_bcd00a9d / the operator field report) --------------
# Empirical (scratch probe g8-chipprobe-43854, 2026-08-18, ~212-col pane):
# single-line send-keys -l literal at 800 chars, CHIPS at 900+; 800-char
# 8-line payload CHIPS; tiny multiline literal. Chip onset is WIDTH-DEPENDENT
# CLI behavior, so the dodge triggers conservatively below the observed onset.
# Over-threshold payloads become: full body -> /tmp pointer file + a ONE-LINE
# banner (the digest-gate pattern) — mechanism, not sender memory.
CHIP_DODGE_MAX_CHARS = 600
CHIP_DODGE_MAX_LINES = 3          # payloads with >2 newlines dodge
CHIP_DODGE_TMP_DIR = os.environ.get("CHIP_DODGE_TMP_DIR", "/tmp")


def chipsafe_text(text, tmp_dir=None):
    """Returns (send_text, pointer_path|None). Under-threshold text passes
    through byte-identical; over-threshold text is written whole to a pointer
    file and replaced by a one-line banner telling the recipient where to
    read. Fail-open: if the pointer write fails, the original text is sent
    (chip risk beats silent loss)."""
    t = text or ""
    if len(t) <= CHIP_DODGE_MAX_CHARS and t.count("\n") < CHIP_DODGE_MAX_LINES:
        return t, None
    import time as _t
    path = os.path.join(tmp_dir or CHIP_DODGE_TMP_DIR,
                        f"agent-inject-{int(_t.time())}-{secrets.token_hex(4)}.md")
    # 0600 from creation (gm msg_173a8de6): the body is operator conversation and /tmp is shared
    # by every local user. The name is unique (time + 8 random hex), so O_EXCL: never write into
    # a file someone else planted, never follow a symlink; umask can only narrow 0600. Every reader
    # of this file (the seat's CLI, services/arturo/endcall.py's delivered_evidence) runs as the same
    # user as the gateway; a split-user install would need the mode widened or the readers moved.
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "w") as fh:
            fh.write(t)
    except OSError:
        return t, None
    return _chip_banner(t, path), path


def _chip_banner(t, path):
    """The one line a long message is typed as (chipsafe_text): also what the CLI queues, so send-now matches it."""
    head = " ".join(t.split())[:120]
    return (f"[LONG-MSG chip-dodge] {head}… — FULL TEXT ({len(t)} chars): "
            f"read {path}")


def _is_prompt_line(line: str) -> bool:
    """True if line starts with any recognized runtime prompt char (Claude ❯, Gemini >, Codex ›)."""
    s = line.strip()
    if not s:
        return False
    if s.startswith("❯") or s.startswith("›") or s.startswith("\u203a"):
        return True
    if s.startswith(">") and not s.startswith(">>"):
        return True
    return False


#: Runtimes the gateway types into only through their own readiness gate (R2 + grok readiness).
#: For grok that is _grok_gateway_ready: a verified signature, gateway_inject_armed() (default
#: ON; off-switch GATEWAY_GROK_INJECT_ARMED=0 or ~/runtime/GATEWAY_GROK_INJECT_DISARMED), an
#: events.jsonl turn that is idle or working, and grok_composer_line_state == 'empty' on an ANSI
#: capture whose footer is the bottom line. Without this, POST /agent-message (phone/watch,
#: dashboard gatewayInject, boundary_delivery) would type into a Grok TUI on the strength of
#: _is_prompt_line, which matches any ❯, including scrollback, and ❯ is also Claude's glyph.
#: ROUTER_GROK_DELIVERY_ARMED is separate; router mail stays held.
UNVERIFIED_COMPOSER_GUARD_RUNTIMES = frozenset({"grok"})


def _composer_signature_verified(runtime) -> bool:
    """runtime_signatures.signature_verified, FAIL-CLOSED: if the signature table cannot be
    read, a guarded runtime counts as unverified (refused), never as verified."""
    try:
        import runtime_signatures as _rs
        return bool(_rs.signature_verified(runtime))
    except Exception:
        return False


#: events.jsonl turn states the gateway may type into a grok pane. 'working' is MEASURED safe
#: on a fenced grok 1.0.50 seat (2 of 2 runs, input landed in waiting_for_model and in
#: streaming_text): grok queues typed input + Enter mid-turn (footer shows "1 queued"), the
#: running turn completes intact, and the queued line runs as the next turn. Same contract as
#: Claude's mid-turn queue. 'unknown' is refused.
GROK_INJECT_TURN_STATES = frozenset({"idle", "working"})


def _grok_gateway_ready(session) -> tuple:
    """(ready, why). Ready only when the signature is verified, the gateway's arm is on (default
    on), events.jsonl says idle or working, and the visible ANSI composer is an empty grok prompt
    with the grok footer under it, on the bottom line. Anything else refuses. This does not call
    _is_prompt_line: a ❯ in scrollback with no footer under it is 'absent'."""
    if not _composer_signature_verified("grok"):
        return False, ("grok composer signature is not verified yet; "
                       "nothing is typed into this pane until it is")
    try:
        import grok_context as _gc
        import runtime_signatures as _rs
    except Exception:
        return False, "grok gateway inject reader unavailable; nothing is typed"
    if not _gc.gateway_inject_armed():
        return False, ("grok gateway inject is switched off "
                       "(GATEWAY_GROK_INJECT_ARMED=0 or runtime/GATEWAY_GROK_INJECT_DISARMED); "
                       "nothing is typed into this pane")
    try:
        turn = _gc.seat_turn_state(session)
    except Exception as e:
        return False, (f"grok events.jsonl unreadable ({type(e).__name__}); "
                       "nothing is typed")
    if not isinstance(turn, dict) or turn.get("state") not in GROK_INJECT_TURN_STATES:
        state = turn.get("state") if isinstance(turn, dict) else "unknown"
        return False, (f"grok turn is {state}; nothing is typed until events.jsonl "
                       "shows a turn boundary")
    raw = _capture_pane(session, lines=0, ansi=True)
    if raw is None:
        return False, "grok pane capture failed; nothing is typed"
    return _grok_screen_ready(raw)


def _grok_screen_ready(raw) -> tuple:
    """(ready, why) for ONE grok capture: an empty grok prompt with its footer as the bottom line.
    verified_inject asks it twice: inside _grok_gateway_ready, and again on the pre-inject capture
    every later gate reads, so a screen that changed in between is refused, not acted on."""
    try:
        import runtime_signatures as _rs
        composer = _rs.grok_composer_line_state(raw or "")
    except Exception as e:
        return False, (f"grok composer classifier failed ({type(e).__name__}); "
                       "nothing is typed")
    if composer != "empty":
        return False, (f"grok composer is {composer}; nothing is typed unless the "
                       "live prompt line is empty")
    # The classifier takes the LAST ❯+footer pair anywhere in the capture. Grok redraws its
    # footer in place (measured: a full pane history holds exactly one footer), so a pair above
    # the bottom is agent output quoting a screen, not the live composer. Anchor it: the footer
    # must be the last non-empty line on screen.
    try:
        _footer_re = _rs.PROMPT_SIGNATURES["grok"]["idle_footer_re"]
        _tail = [ln for ln in _strip_ansi(raw or "").splitlines() if ln.strip()]
        _anchored = bool(_footer_re and _tail and re.search(_footer_re, _tail[-1].strip()))
    except Exception:
        _anchored = False
    if not _anchored:
        return False, ("grok footer is not the bottom line; the composer the classifier "
                       "found is not the live one, so nothing is typed")
    return True, "grok-gateway-ready"


def _status_runtime(st) -> str:
    """The runtime the detector row names (top level, else its process block)."""
    rt = st.get("runtime") if isinstance(st, dict) else None
    if not rt and isinstance(st, dict) and isinstance(st.get("process"), dict):
        rt = st["process"].get("runtime")
    return (rt or "").strip().lower()


def verified_inject(session, text, force=False, idle_only=False, source="mail", interrupt=False, clear_draft=False,
                    draft=None):
    """_verified_inject_locked under the ONE cross-process pane lock (pane_lock.py) for the WHOLE
    call, gates included: the composer read that protects the operator's typed text must not race another
    typer's in-flight burst (measured in test_pane_lock_race: read outside the lock, a router paste
    mid-delivery looked like the operator's draft). Busy past PANE_LOCK_WAIT_S -> 'busy', nothing typed.
    Runs on executor threads only (the /agent-message handler, approval_resume's cron).

    A seat switched to headless (scripts/headless_switch.py, Claude only, default off) is not
    typed into: its words go to the seat's supervisor over stdin instead (_headless_inject)."""
    hl_seat = _headless_seat_for(session)
    if source == "person" and (text or "").strip() == "/compact" and not _compact_allowed(session, hl_seat):
        # A person's /compact is our switch, never the CLI's own; until it is turned on for a seat, nothing is sent
        # anywhere: not to the pane, not to the supervisor.
        return False, {"reason": "compact_refused", "detail": COMPACT_OFF}
    if clear_draft and source != "person":
        # Only a person's own surface may empty an input box; a mail caller asking for it is refused, never sent with
        # force alone (that would append to the draft).
        return False, {"reason": "clear_unverified", "activity": "Only a person's own app can clear an agent's "
                       "input box; nothing was typed.", "can_clear": False}
    if hl_seat and clear_draft:
        # No input box to clear: its words go to a supervisor, not a pane.
        return False, {"reason": "clear_unverified", "state": "headless", "headless": True,
                       "activity": CLEAR_UNSUPPORTED_WORDS, "can_clear": False}
    if hl_seat:
        ok, info = _headless_inject(hl_seat, text, idle_only=idle_only, source=source)
        if ok and interrupt and source == "person":
            # No pane, no Escape: the supervisor queues the words to the CLI's stdin. Said plainly, never a
            # silent "delivered-now" (the seat's own interrupt control request is the stop button's job).
            info = {**info, "interrupt_failed": "headless seat: no pane to interrupt; the words went to its "
                                                "supervisor's queue"}
        return ok, info
    with _pane_guard(session) as _pane_held:
        if not _pane_held:
            return False, {"reason": "busy", "state": "busy",
                           "activity": "another sender is typing into this pane"}
        if source == "person":
            # A person's words are typed mid-turn only after the composer is looked at again right
            # before the keys (_mid_turn_recheck). Mail keeps its call exactly as it was. `interrupt` (a
            # person's "now": Escape first, then the words) and clear_draft exist only on this path.
            _kw = {"clear_draft": True, "draft": draft} if clear_draft else {}
            ok, info = _verified_inject_locked(session, text, force, idle_only, strict_mid_turn=True,
                                               interrupt=bool(interrupt), **_kw)
            if not ok and "can_clear" not in info and (info.get("composer_text") or info.get("stranded")):
                # A composer hold: say whether this pane's box can be cleared from here ("Clear it and send mine").
                info = {**info, "can_clear": _clear_supported(session)}
            return ok, info
        return _verified_inject_locked(session, text, force, idle_only)


COMPACT_OFF = "Compacting isn't turned on for this agent yet."


def _clear_supported(session) -> bool:
    """Whether a person's clear_draft can empty this pane's input box: a pane seat whose runtime's keys are measured
    (CLEAR_DRAFT_RUNTIMES). Any failure to read the runtime reads as no."""
    try:
        return _status_runtime(_agent_status().get_agent_status(session) or {}) in CLEAR_DRAFT_RUNTIMES
    except Exception:  # noqa: BLE001
        return False


def _is_test_seat(session) -> bool:
    """Its registry row says test: true (by seat id or tmux session), the router's own test-seat rule."""
    reg = (_load_json(ORCH_DIR / "registry.json") or {}).get("agents") or {}
    for name, row in reg.items():
        if isinstance(row, dict) and row.get("test") is True and session in (name, row.get("tmux_session")):
            return True
    return False


COMPACT_GATE = Path(__file__).resolve().parent.parent / "contract" / "compact-gate.json"
_compact_gate_cache = {"mtime": None, "doc": None}


def _compact_gate():
    """contract/compact-gate.json ({"needs_headless", "needs_test_seat", "cases"}), re-read when it changes; None
    when it cannot be read (and then nothing is allowed)."""
    try:
        m = COMPACT_GATE.stat().st_mtime
    except OSError:
        return None
    if _compact_gate_cache["mtime"] != m:
        try:
            doc = json.loads(COMPACT_GATE.read_text())
            doc = doc if isinstance(doc, dict) else None
        except (OSError, ValueError):
            doc = None
        _compact_gate_cache.update(mtime=m, doc=doc)
    return _compact_gate_cache["doc"]


def _compact_allowed(session, hl_seat=None) -> bool:
    """Whether a person's /compact may run for this seat, by the rule in contract/compact-gate.json (today: only a
    TEST seat that runs headless; a seat in Dev reads as not headless). An unreadable rule refuses."""
    gate = _compact_gate()
    if gate is None:
        return False
    if gate.get("needs_headless", True) and not hl_seat:
        return False
    if gate.get("needs_test_seat", True) and not _is_test_seat(session):
        return False
    return True


def _headless_seat_for(session):
    """The seat id when `session` is a switched-on headless Claude seat, else None. Any failure
    to read the switch reads as off: the seat keeps its tmux path."""
    try:
        import headless_switch
        return headless_switch.headless_seat(session, orch_dir=ORCH_DIR)
    except Exception as e:  # noqa: BLE001 — the switch file is advisory; tmux is the default path
        log.warning(f"headless switch unreadable for {session}: {e!r}")
        return None


def _headless_inject(seat, text, idle_only=False, source="mail"):
    """verified_inject for a headless seat: the message is handed to the seat's supervisor,
    which writes it to the warm process's stdin once (it dedupes by id) and reports queued,
    then delivered when the CLI echoes it. Same reply shape as the pane path, so every caller
    (/agent-message, approval_resume) is unchanged.

    Refused, nothing sent: /exit and /quit (as on the pane path); slash commands that must run
    on an idle prompt (idle_only: the model switch), which a headless seat does not take yet;
    a held question or permission (the pane path refuses a menu the same way); no supervisor."""
    import uuid as _uuid
    import headless_switch
    if _SLASH_CMD_RE.match(text or ""):
        return False, {"reason": "slash_command_refused",
                       "detail": "session-ending command (/exit, /quit) refused "
                                 "on the message path"}
    if idle_only:
        return False, {"reason": "busy", "state": "headless", "headless": True,
                       "activity": "this seat runs headless; slash commands are not sent to it yet"}
    text = (text or "").rstrip("\r\n")
    msg_id = f"gw-{_uuid.uuid4().hex}"
    try:
        out = headless_switch.send(seat, text, msg_id, source=source)
    except headless_switch.SupervisorDown as e:
        return False, {"reason": "busy", "state": "offline", "headless": True,
                       "activity": f"the seat's headless supervisor is not running ({e})"}
    if not out.get("ok"):
        if out.get("reason") == "waiting":
            return False, {"reason": "busy", "state": "waiting", "headless": True,
                           "activity": "A question or permission is waiting — needs the operator"}
        return False, {"reason": "send_failed", "state": "headless", "headless": True,
                       "detail": out.get("reason")}
    return True, {"state": "headless", "attempts": 1, "headless": True, "message_id": msg_id,
                  "msg_state": out.get("state")}


def _verified_inject_locked(session, text, force=False, idle_only=False, strict_mid_turn=False, interrupt=False,
                            clear_draft=False, draft=None):
    """Inject text into an agent pane with VERIFIED submit.

    strict_mid_turn (a person's send, verified_inject source="person"): when the pane is mid-turn,
    _mid_turn_recheck looks at it once more immediately before the keys, under the send lock, and
    refuses as busy (the handler then holds it for the turn boundary) if it stopped being safe.

    interrupt (a person's "now", only with strict_mid_turn): when the pane is mid-turn and that last look is
    safe, Escape goes first (the CLI's own interrupt: the running step ends and the turn stops cleanly), the
    composer is waited for (INTERRUPT_WAIT_S), the pane is looked at once more, and only then are the words
    typed: the seat reads them at once instead of at its next tool boundary. Never on a menu, a permission
    prompt or typed text (the same holds refuse first). A turn that does not stop in time is steered as
    today and the answer says so (interrupt_failed). The default send never sends Escape. Escape goes ONLY when
    one fresh look at the screen draws the CLI's spinner above the input box (_turn_above_composer): with
    nothing on screen that reads as a turn (a stale detector) the words go onto the idle prompt (outcome
    delivered-now); with something that reads as a turn but no spinner above the input box (a quoted hint) no
    Escape and the conservative delivered-steer. Under force with text in the composer there is no Escape either
    (what Escape does to a draft is not measured: it may discard it); without force, text found at that look refuses
    the send.

    Returns (ok, info). The merge-3 failure class = Enter swallowed by the
    composer's async paste ingest -> instruction sits unsubmitted. Sequence:
      1. detector gate: only when the pane is an idle Claude prompt
      2. startup grace gate: process uptime >= 10s (ensures stdin listener attached)
      3. send text literally (-l; no key interpretation, normalized)
      4. wait for composer ingest
      5. Enter; verify the composer actually cleared (text left the input box);
         retry Enter once if still idle/unsubmitted, then report honestly.

    force=True (human override, the operator 2026-08-09): ghost suggestions in the
    composer used to be indistinguishable from typed text and always blocked.
    The v2 detector now discriminates by STYLE (ghosts render dim/SGR-2, typed
    text renders default — agent-state-truth, verified live 2026-08-09), so
    ghosts no longer block automatically. force remains the human override for
    detector-state stranded_input / edge cases. It NEVER skips the active-turn
    gate.

    clear_draft=True (a person's "clear it and send mine", only with force): under the send lock, before anything is
    typed, the input box is emptied with _clear_composer and read back; the words are typed only into a box that reads
    empty, else nothing is typed (reason clear_unverified, with what the box still holds). `draft`, when given, is the
    text the person saw: a box that holds anything else is not touched. Claude Code only (CLEAR_DRAFT_RUNTIMES).
    """
    import time as _time
    # Session-killer guard: refuse /exit and /quit as message text (see
    # _SLASH_CMD_RE note). Other slash commands pass through per the operator's ruling.
    if _SLASH_CMD_RE.match(text or ""):
        return False, {"reason": "slash_command_refused",
                       "detail": "session-ending command (/exit, /quit) refused "
                                 "on the message path — kill sessions via "
                                 "orchestra-builder/terminal, not chat"}
    st = _agent_status().get_agent_status(session)
    state = _STATE_MAP.get(st.get("state"), st.get("state"))
    # R2 + grok readiness: a grok pane must pass _grok_gateway_ready before any other gate and
    # regardless of force — force is the human override for stranded input, not for typing into
    # a TUI whose prompt has never been verified, whose arm is off, whose turn is unknown, or
    # whose composer is not an empty live prompt. The reason stays "unverified-composer" so
    # callers keep the same refusal. Mail is not lost: the router keeps msg_store rows pending
    # (and scripts/grok_mail_watch.py wakes a grok seat); a direct /agent-message caller gets
    # the gate's reason back.
    _rt = _status_runtime(st)
    if clear_draft and _rt not in CLEAR_DRAFT_RUNTIMES:
        return False, {"reason": "clear_unverified", "state": _STATE_MAP.get(st.get("state"), st.get("state")),
                       "activity": CLEAR_UNSUPPORTED_WORDS, "runtime": _rt, "can_clear": False}
    if _rt in UNVERIFIED_COMPOSER_GUARD_RUNTIMES:
        _ready, _why = _grok_gateway_ready(session)
        if not _ready:
            return False, {"reason": "unverified-composer", "state": state, "runtime": _rt,
                           "activity": _why}
    # ENUMERATE THE SAFE CASES AND DENY THE REST: idle, plus mid-turn (the CLI queues), plus
    # stalled (mid-turn that stopped moving — still a live prompt, see STALLED_STATES), plus
    # the composer-holds classes only under an explicit human force. waiting_permission,
    # stopped, crashed and offline all fall through to the refusal below.
    allowed = (INJECTABLE_STATES | MID_TURN_STATES | STALLED_STATES
               | ({"stranded_input", "queued_input"} if force else set()))
    # idle_only: a slash command must RUN now, not queue. /model typed mid-turn is queued by the
    # CLI and runs when the turn ends: after the model switcher has already restored the host
    # setting and let go of its lock, so the CLI would rewrite the host default unwatched.
    if idle_only:
        allowed = set(INJECTABLE_STATES)
    elif _status_runtime(st) not in MID_TURN_QUEUE_RUNTIMES:
        allowed -= MID_TURN_STATES | STALLED_STATES
    if st.get("state") not in allowed:
        info = {"reason": "busy", "state": state,
                "activity": st.get("activity") or ""}
        if isinstance(st.get("stranded"), dict):
            info["stranded"] = st["stranded"]      # surface text + age honestly
        if st.get("state") in ("stranded_input", "queued_input"):
            # The FULL composer text (stranded.text stops at 200): the exact string a device can
            # echo back to submit or clear it.
            full = _typed_on_prompt_line(_capture_pane(session, lines=0, ansi=True) or "")
            if full:
                info["composer_text"] = full
        return False, info

    # SECOND, INDEPENDENT MENU REFUSAL. The composer-presence check below does NOT hold this line
    # on its own: _is_prompt_line treats a leading '>' as a prompt, and a permission menu renders
    # its selected option as "> 1. Yes" (measured live), so a real menu screen passes it.
    # pending_menu is the detector's own menu witness, independent of both the state map and the
    # screen heuristic, so a menu has to clear BOTH mechanisms.
    pending_menu = st.get("pending_menu")
    if isinstance(pending_menu, dict) and pending_menu:
        return False, {"reason": "busy", "state": "waiting",
                       "activity": "Menu/permission prompt is pending — needs the operator"}

    # Startup grace gate: require process uptime >= 10.0s so CLI readline/ink raw mode listeners are attached.
    uptime_fn = getattr(_agent_status(), "get_process_uptime_s", None)
    if callable(uptime_fn):
        uptime_s = uptime_fn(session)
        if uptime_s is not None and uptime_s < 10:
            return False, {"reason": "initializing", "state": state, "uptime_s": uptime_s,
                           "activity": f"Agent process is initializing ({uptime_s}s < 10s)"}

    # The pre-inject screen: what the gates below and the submit witness read.
    pre_raw = _capture_pane(session, lines=0, ansi=True) or ""
    pre = _strip_ansi(pre_raw)
    # A grok pane's readiness was read on an earlier capture; the screen every gate below acts on
    # must pass it too, or a screen that changed in between (a draft typed, the footer gone, a
    # rating prompt up) would get the text, an Enter or a '0'. Regardless of force, like the gate.
    _grok = _rt in UNVERIFIED_COMPOSER_GUARD_RUNTIMES
    if _grok:
        _ready, _why = _grok_screen_ready(pre_raw)
        if not _ready:
            return False, {"reason": "unverified-composer", "state": state, "runtime": _rt,
                           "activity": _why}

    # Auto-dismiss modal rating prompts (e.g. Antigravity "How's the CLI experience so far? [0] Skip")
    if not _grok and any("How's the CLI experience so far" in ln or "[0] Skip" in ln for ln in pre.splitlines()):
        with _send_lock_held(session) as _send_held:
            if not _send_held:
                return False, {"reason": "busy", "state": "busy", "activity": SEND_LOCK_BUSY_WORDS}
            _tmux("send-keys", "-t", _st(session), "0")
            _time.sleep(RATING_DISMISS_WAIT_S)
            pre_raw = _capture_pane(session, lines=0, ansi=True) or ""
            pre = _strip_ansi(pre_raw)

    # A LIVE TURN IS NO LONGER A REFUSAL (see MID_TURN_STATES): it is MEASURED here, because the
    # submit verification below needs to know whether the turn predates our Enter.
    turn_already_running = _pane_shows_active_turn(pre)
    if idle_only and _turn_above_composer(pre):   # the detector said idle; the screen says otherwise
        return False, {"reason": "busy", "state": "working",
                       "activity": "A turn is running; this needs an idle agent"}
    # THE POSITIVE GATE: no composer on screen = nothing accepts input. This refuses a
    # menu/permission prompt whose detector state lagged behind the screen, and a pane that is
    # not a CLI prompt at all, without asking whether the agent is busy.
    if not _pane_has_composer(pre):
        return False, {"reason": "busy", "state": state,
                       "activity": ("No composer accepting input on screen "
                                    "(menu/permission prompt, or not a live CLI prompt)")}
    # NEVER paste over typed-but-unsubmitted input (standing the operator rule: he
    # sometimes types directly into agent sessions — that text is sacred), mid-turn included.
    # Dim-styled ghost suggestions are NOT typed input and do not block.
    # A grok pane's typed-text check is the grok classifier above ('empty' on this same capture,
    # held even under force); the generic reader would read grok's footer row as a draft.
    if not force and not _grok:
        # composer_state is the ONE SGR-aware reader (gm ghost-suggestion commission), asked
        # about the live prompt line itself so a working screen does not hide a draft.
        typed = _typed_on_prompt_line(pre_raw) or ""
        if typed:
            return False, {"reason": "busy", "state": state,
                           "activity": "Composer has unsubmitted text",
                           "composer_text": typed}       # FULL: a device echoes it back exactly

    # task #16: over-threshold payloads dodge the paste-chip mechanically —
    # the pane receives a one-line banner + /tmp pointer, never a chippable body.
    # (Slash-guard above ran on the ORIGINAL text; the banner cannot be a slash.)
    text = (text or "").rstrip("\r\n")
    text, _chip_pointer = chipsafe_text(text)

    marker = text.strip().splitlines()[0][:40] if text.strip() else ""
    # Per-session send mutex (F3): serialize this keystroke burst against a
    # concurrent /agent-suggest (two-phase Tab->Enter) or /agent-key on the
    # same pane so their keystrokes can't interleave.
    mid_turn = st.get("state") in (MID_TURN_STATES | STALLED_STATES)
    force_look = force        # the typed-text licence of the looks below (a verified clear_draft turns it off)
    with _send_lock_held(session) as _send_held:
        if not _send_held:
            return False, {"reason": "busy", "state": "busy", "activity": SEND_LOCK_BUSY_WORDS}
        # TYPED-NOT-ENTERED JOURNAL (gm msg_40dcd58a): the row exists from just before the text is
        # typed until the submit is verified, so a process killed in between (crash, SIGKILL, a
        # respawn-pane -k) leaves evidence the next start reconciles (reconcile_inject_journal).
        # A forced send skips the typed-text guard, so it could append to a half-sent message an
        # earlier process left (its row still marked typed) and overwrite that row: the evidence
        # the next start needs. Refuse instead; the person clears or sends that text first.
        _left = inject_journal.row_for(session)
        if force and not clear_draft and isinstance(_left, dict) and _left.get("typed") is True:
            return False, {"reason": "busy", "state": state,
                           "activity": "A message an earlier gateway typed but never entered is "
                                       "recorded for this pane; send or clear it first",
                           "composer_text": _left.get("text") or ""}
        cleared_draft = None
        if clear_draft:
            # The person asked for the box to be emptied first. `draft` (what they saw) must match what is there now:
            # words typed since then are never cleared. Nothing of theirs is typed unless the box then reads empty.
            seen = _typed_on_prompt_line(_capture_pane(session, lines=0, ansi=True) or "")
            if seen is None:
                return False, {"reason": "clear_unverified", "state": state, "activity": CLEAR_UNREADABLE_WORDS,
                               "box_unreadable": True, "can_clear": True}
            if draft is None or seen != draft.strip():
                return False, {"reason": "clear_unverified", "state": state, "activity": CLEAR_CHANGED_WORDS,
                               "composer_text": seen, "can_clear": True}
            removed, left, why = _clear_composer(session, seen)
            if left != "":
                log.info(f"inject {session}: clear_draft not verified ({why}; "
                         f"{'box unreadable' if left is None else f'{len(left)} chars left'}), nothing typed")
                out = {"reason": "clear_unverified", "state": state, "can_clear": True,
                       "activity": {"changed": CLEAR_CHANGED_WORDS, "grew": CLEAR_STOPPED_WORDS,
                                    "unreadable": CLEAR_UNREADABLE_WORDS}.get(why, CLEAR_UNVERIFIED_WORDS)}
                if left is None:
                    out["box_unreadable"] = True       # never '' : the draft may still be there
                else:
                    out["composer_text"] = left
                if removed:
                    out["cleared_draft"] = removed     # keys DID land: what they took out
                return False, out
            if isinstance(_left, dict):
                inject_journal.clear(session)      # an earlier gateway's typed-not-entered text was in that box
            cleared_draft = removed or ""
            # force was the licence for the draft the person saw, and it is gone: every look from here on runs with
            # the typed-text check ON, so text that appears after the clear is never appended to.
            force_look = False
            log.info(f"inject {session}: clear_draft emptied the box ({len(cleared_draft)} chars)")
        try:
            inject_journal.record(session, text, marker)
        except OSError as e:   # FAIL CLOSED: an unjournaled inject is unrecoverable if the process
            # dies before Enter, so nothing is typed.
            print(f"[watch_gateway] inject journal write failed for {session}: {e}", file=sys.stderr)
            out = {"reason": "journal_unwritable", "state": state, "detail": str(e)}
            if cleared_draft is not None:
                out["cleared_draft"] = cleared_draft       # the box WAS emptied; nothing of theirs typed
            return False, out
        interrupted, interrupt_failed, typed_on_idle = False, None, False
        esc_sent, esc_stopped = False, False
        if strict_mid_turn and (mid_turn or turn_already_running):
            # The LAST look, as late as it can be: after the journal row (its mkdir and write took time a person
            # at the pane could have used to type) and immediately before the keys. A refusal clears the row.
            unsafe = _mid_turn_recheck(session, force=force_look)
            if unsafe:
                inject_journal.clear(session)                          # nothing was typed
                out = {"reason": "busy", "state": state, "recheck": unsafe["why"],
                       "activity": MID_TURN_RECHECK_WORDS.get(unsafe["why"], unsafe["why"])}
                if unsafe.get("composer_text"):
                    out["composer_text"] = unsafe["composer_text"]     # FULL: a device echoes it back exactly
                if cleared_draft is not None:
                    out["cleared_draft"] = cleared_draft       # the box WAS emptied; nothing of theirs typed
                return False, out
            if interrupt:
                # ONE fresh look decides everything about the Escape (a capture is evidence: nothing it shows is
                # thrown away): a menu or permission -> refuse before any Escape; text in the composer -> refused
                # without force (it appeared since the recheck above), and under force no Escape (what Escape does
                # to the draft force appends to is not measured); no spinner drawn above the input box -> no Escape, the words go in
                # as a plain send; the CLI's spinner above the input box -> Escape.
                raw_look = _capture_pane(session, lines=0, ansi=True)
                strict = _mid_turn_recheck(session, force=False, raw=raw_look if raw_look is not None else "")
                plain_look = _strip_ansi(raw_look or "")
                if strict and (strict["why"] != "composer_text" or not force_look):
                    # A menu, a permission, a chip, or (without force) text that appeared since the recheck above:
                    # the operator's own text is sacred, so nothing is typed, and no Escape.
                    inject_journal.clear(session)
                    out = {"reason": "busy", "state": state, "recheck": strict["why"],
                           "activity": MID_TURN_RECHECK_WORDS.get(strict["why"], strict["why"])}
                    if strict.get("composer_text"):
                        out["composer_text"] = strict["composer_text"]
                    if cleared_draft is not None:
                        out["cleared_draft"] = cleared_draft       # the box WAS emptied; nothing of theirs typed
                    return False, out
                if strict:
                    # force only: the draft is appended to, as force means, but no Escape (what Escape does to a draft
                    # is not measured; it may discard it).
                    interrupt_failed = ("typed text in the composer; force appends to it, and Escape was not sent "
                                        "(its effect on a draft is not measured)")
                elif not _turn_above_composer(plain_look):
                    if _pane_shows_active_turn(plain_look):
                        # Something on screen reads as a turn (a quoted hint, or a spinner drawn where the anchored
                        # read cannot see it): no Escape, and the conservative label stays (the words may be queued).
                        interrupt_failed = ("a turn may be running but no spinner is drawn above the input box; "
                                            "typed as a steer, no Escape")
                    else:
                        # Nothing on screen reads as a turn: the detector is stale. The words go onto the idle prompt.
                        typed_on_idle = True
                        interrupt_failed = "no running turn on screen; typed without Escape"
                else:
                    # A person's "now": a turn is drawn above the composer, so Escape ends the running step (the
                    # CLI's own interrupt), the composer comes back, and the words are typed into an idle prompt.
                    # Whatever the wait found, the pane is looked at ONCE MORE before the keys, with the typed-text
                    # check ON even under force: text that was not there before the Escape is never what force
                    # meant to append to. (Measured 2026-11-25 on Claude Code 2.1.284 only, 2 of 2 runs: Escape
                    # does NOT restore queued input to the composer, it SUBMITS it as the next turn. Codex and
                    # Gemini were not measured; the look after Escape refuses any text whichever way a CLI behaves.)
                    sent, stopped = _interrupt_turn(session)
                    esc_sent, esc_stopped = sent, stopped
                    unsafe = _mid_turn_recheck(session, force=False)
                    if unsafe:
                    # Nothing typed. escape_sent tells the person (and the API) that their agent's step WAS
                    # interrupted even though the words were not delivered: a held answer carries it, a 409 too.
                        inject_journal.clear(session)
                        out = {"reason": "busy", "state": state, "recheck": unsafe["why"], "escape_sent": sent,
                               "turn_stopped": stopped,
                               "activity": MID_TURN_RECHECK_WORDS.get(unsafe["why"], unsafe["why"])}
                        if unsafe.get("composer_text"):
                            out["composer_text"] = unsafe["composer_text"]
                            if stopped:
                                # Text that was not there before the Escape: someone typing, or the CLI's own
                                # doing. Neither may be typed over; the person sends or clears it first.
                                out["activity"] = ("Escape stopped the turn and text appeared in the composer "
                                                   "(someone typing, or the CLI's own): send or clear it first")
                        log.info(f"inject {session}: Escape sent (stopped={stopped}), nothing typed: "
                                 f"{unsafe['why']}")
                        if cleared_draft is not None:
                            out["cleared_draft"] = cleared_draft       # the box WAS emptied; nothing of theirs typed
                        return False, out
                    if stopped:
                        interrupted = True
                    elif sent:
                        # Escape was sent and the turn kept going (a step that ignores it, or a slow stop): the
                        # words go in as a steer, as the default send would, and the answer says the interrupt failed.
                        interrupt_failed = f"the turn did not stop within {INTERRUPT_WAIT_S:g} s after Escape"
                    else:
                        interrupt_failed = "the Escape keystroke did not reach the pane"
        if cleared_draft is not None:
            # After a clear the words go only into a box that reads empty, on EVERY path (idle and stranded had no
            # read between the clear and the keys): one more look immediately before them, typed-text check ON.
            refill = _mid_turn_recheck(session, force=False)
            if refill:
                inject_journal.clear(session)                          # nothing was typed
                out = {"reason": "clear_unverified", "state": state, "recheck": refill["why"], "can_clear": True,
                       "cleared_draft": cleared_draft,                 # the box WAS emptied; nothing of theirs typed
                       "activity": (CLEAR_REFILLED_WORDS if refill["why"] == "composer_text"
                                    else MID_TURN_RECHECK_WORDS.get(refill["why"], refill["why"]))}
                if refill.get("composer_text"):
                    out["composer_text"] = refill["composer_text"]
                if refill["why"] == "no_composer":
                    out["box_unreadable"] = True
                if esc_sent:
                    out["escape_sent"] = True
                    out["turn_stopped"] = esc_stopped
                log.info(f"inject {session}: box not empty after clear_draft ({refill['why']}), nothing typed")
                return False, out
        r = _tmux("send-keys", "-t", _st(session), "-l", text)
        if r.returncode != 0:
            inject_journal.clear(session)          # nothing was typed
            out = {"reason": "send_failed", "state": state}
            if cleared_draft is not None:
                out["cleared_draft"] = cleared_draft       # the box WAS emptied; nothing of theirs typed
            return False, out
        try:
            inject_journal.mark_typed(session)     # only now may a next-start reconcile press Enter
        except OSError as e:
            print(f"[watch_gateway] inject journal mark failed for {session}: {e}", file=sys.stderr)
        _time.sleep(INJECT_INGEST_WAIT_S)

        for attempt in (1, 2):
            if attempt > 1:
                # On retry, check if still idle/unsubmitted before sending another Enter. OUR OWN
                # unsubmitted text reads stranded_input/queued_input, which `allowed` admits only
                # under force, so the retry would give up on exactly the state its first swallowed
                # Enter created. Our text still in the live composer is the evidence that the
                # retry Enter is ours to press.
                st_retry = _agent_status().get_agent_status(session)
                own_text_waiting = (st_retry.get("state") in ("stranded_input", "queued_input")
                                    and inject_journal.is_ours(
                                        live_composer.strip().lstrip("❯>›\u203a"), text))
                if st_retry.get("state") not in allowed and not own_text_waiting:
                    break
            _tmux("send-keys", "-t", _st(session), "Enter")
            _time.sleep(ENTER_CHECK_WAIT_S[0] if attempt == 1 else ENTER_CHECK_WAIT_S[1])
            pane = _strip_ansi(_capture_pane(session, lines=0) or "")   # visible only
            # Submitted messages ALSO render as "❯ text" or "> text" in scrollback — only the
            # BOTTOM-MOST prompt line is the live composer. Submit is verified when that
            # line no longer holds the text (or a new turn visibly started).
            last_composer = _bottom_composer_rows(pane)
            live_composer = last_composer
            try:
                find_chrome_fn = getattr(_agent_status(), "_find_chrome", None)
                if callable(find_chrome_fn):
                    chrome = find_chrome_fn(pane.splitlines())
                    if chrome and "composer_text" in chrome:
                        live_composer = chrome["composer_text"]
            except Exception:
                pass

            # Whitespace-blind: a marker wrapped across rows comes back with a space or a row
            # break inside it, and must still read as our text in the box.
            _flat = lambda v: "".join(str(v or "").split())
            still_in_composer = bool(marker) and (_flat(marker) in _flat(live_composer)
                                                  or _flat(marker) in _flat(last_composer))
            # defensive (task #16): a chip in the composer = payload landed but
            # unsubmitted — keep retrying Enter, never read it as submitted.
            if any(p in live_composer or p in last_composer for p in ("[Pasted text", "[Pasted Content", "[Pasted")):
                still_in_composer = True
            # ⚠ A VISIBLE TURN IS A FALSE WITNESS MID-TURN. A turn that was ALREADY running before
            # we typed is not evidence that our Enter landed: keying success on it would report a
            # swallowed Enter as a successful send, which is the merge-3 class this verified
            # submit exists to catch. Mid-turn, the only honest witness is that the composer
            # CLEARED (the text left the box / became a queued entry).
            turn_visible = ("esc to interrupt" in pane or "esc to cancel" in pane
                            or any(c in pane for c in "⣾⣽⣻⢿⡿⣟⣯⣷"))
            turn_started_now = turn_visible and not turn_already_running
            if turn_started_now or not still_in_composer:
                inject_journal.clear(session)
                ok_info = {"state": state, "attempts": attempt}
                if cleared_draft is not None:
                    ok_info["cleared_draft"] = cleared_draft           # what the person's clear removed
                if interrupted:
                    ok_info["interrupted"] = True                      # Escape, then the words: read at once
                elif (mid_turn or turn_already_running) and not typed_on_idle:
                    # Typed into a running turn: the CLI holds it in its own queue until the turn ends.
                    ok_info["queued_mid_turn"] = True
                if interrupt_failed:
                    ok_info["interrupt_failed"] = interrupt_failed
                if _chip_pointer:
                    ok_info["chip_dodge_pointer"] = _chip_pointer
                return True, ok_info
        # CLEAR-OWN, NEVER DROP (gm msg_2291dee3): our text still in the composer after both Enters
        # = not submitted. Clear exactly that (C-u), verify, and hand the words back to the caller
        # (text_returned; /agent-message holds them for the boundary when the client accepts
        # "held"). Someone else's text, or a clear we cannot verify, is left alone and the journal
        # row stays for the next start's reconcile.
        def _composer_now():
            scr = _strip_ansi(_capture_pane(session, lines=0) or "")
            cl = [ln for ln in scr.splitlines() if _is_prompt_line(ln)]
            return (cl[-1] if cl else "").strip().lstrip("❯>›\u203a").strip()
        cleared = False
        # HUMAN-SAFE: no tmux primitive clears "only if unchanged", so a person typing straight
        # into the pane could add words between our read and C-u. One can only type into a pane
        # through an ATTACHED client: with one attached we never clear; the text stays in front of
        # them, the journal row stays, and the caller is told.
        viewer = _client_attached(session)
        if not viewer and inject_journal.is_ours(_composer_now(), text):   # EXACT: nothing of anyone else's
            _tmux("send-keys", "-t", _st(session), "C-u")
            _time.sleep(CLEAR_WAIT_S)
            cleared = not _composer_now().strip()
        if cleared:
            inject_journal.clear(session)
        fail_info = {"reason": "unverified_submit", "state": state, "cleared": cleared}
        if cleared_draft is not None:
            fail_info["cleared_draft"] = cleared_draft                 # the person's clear did happen
        if esc_sent:
            fail_info["escape_sent"] = True
            fail_info["turn_stopped"] = esc_stopped
        if viewer:
            fail_info["not_cleared_because"] = "a client is attached to this pane"
        if cleared:
            fail_info["text_returned"] = text
        if _chip_pointer:
            fail_info["chip_dodge_pointer"] = _chip_pointer
        return False, fail_info


#: What a person is told when the last look before the keys found the pane no longer safe.
MID_TURN_RECHECK_WORDS = {
    "permission_pending": "A permission prompt is waiting (hook); nothing was typed",
    "no_composer": "The composer left the screen (menu or prompt); nothing was typed",
    "stranded_chip": "A pasted chip sits unsent in the composer; nothing was typed",
    "composer_text": "Text was typed into the composer; nothing was typed over it",
}
#: Appended to a held answer's activity by the handler, which is the only place that knows a hold happened.
HELD_FOR_BOUNDARY_WORDS = "held for the turn boundary"
#: Same trust window as agent-status.py HOOK_WAITING_TTL_S (a Notification hook older than this is stale).
MID_TURN_HOOK_WAITING_TTL_S = 900


#: Every sleep a send spends under the pane lock, by name, so the interrupt's budget below is computed from the
#: same numbers the code sleeps (a literal changed in one place cannot drift from the sum).
RATING_DISMISS_WAIT_S = 0.5                 # after "0" to a rating prompt, before the pre-inject capture
ENTER_CHECK_WAIT_S = (2.5, 2.0)             # after Enter, first and later attempts (the submit witness)
CLEAR_WAIT_S = 0.5                          # after C-u, before the composer is read back
#: A person's "clear it and send mine" (clear_draft): the keys that empty a Claude Code input box, one at a time, each
#: followed by a fresh read of the box. Measured on Claude Code 2.1.284 (lab pane, 2026-12-19): C-u empties one
#: SCREEN row (a 344-character draft at 120 columns took 3); on a multi-line draft C-u at an empty row does nothing
#: and BSpace joins it to the row above; a "/login" draft (its slash menu open) is gone after one C-u; C-u on a draft
#: typed during a running turn empties it and the turn keeps running ("esc to interrupt" still drawn). Escape is never
#: used: twice it clears the box too, but on a running turn it interrupts it.
CLEAR_DRAFT_RUNTIMES = frozenset({"claude"})
CLEAR_DRAFT_STEP_WAIT_S = 0.2               # after each key, before the box is read again
#: The 5 s budget ends the loop first: at 0.2 s per key plus a capture it allows about 24 C-u (about 12 C-u/BSpace
#: pairs), a few hundred characters at 120 columns. A longer draft is refused as not verified, never typed onto.
CLEAR_DRAFT_MAX_KEYS = 60                   # rounds of C-u (+ BSpace when C-u changed nothing), not single keys
CLEAR_DRAFT_STALL_ROUNDS = 4                # C-u + BSpace rounds in a row that change nothing (each empty row costs one)
#: Held under the pane lock: a clear_draft send can hold it for about 5.4 (clear) + 1 (ingest) + 4.5 (submit witness)
#: + 0.75 (overhead) = ~11.7 s, over PANE_LOCK_WAIT_S (8 s). A concurrent sender then times out as busy (a person's
#: send is held as pane_lock, mail is retried): accepted for a rare person action.
CLEAR_DRAFT_BUDGET_S = 5.0
CLEAR_UNVERIFIED_WORDS = ("Couldn't clear the agent's input box, so nothing was typed. "
                          "It still holds the text shown.")
CLEAR_CHANGED_WORDS = ("The agent's input box changed since you looked, so nothing was cleared or typed. "
                       "It now holds the text shown.")
CLEAR_STOPPED_WORDS = ("The agent's input box changed while it was being cleared (someone may be typing there), "
                       "so clearing stopped and nothing was typed. It now holds the text shown.")
CLEAR_UNREADABLE_WORDS = ("Couldn't read the agent's input box (a menu may be open), so nothing was typed. "
                          "Your text may still be in it.")
CLEAR_REFILLED_WORDS = ("The agent's input box was emptied, but text appeared in it before your words went in, "
                        "so nothing was typed. It now holds the text shown.")
CLEAR_UNSUPPORTED_WORDS = "This agent's input box can't be cleared from here, so nothing was typed."
CLEARED_THEN_HELD_WORDS = "The agent's input box was emptied first."


def _flat_text(v) -> str:
    """Whitespace-blind form of a box read: a wrapped draft comes back with row breaks where the screen wrapped it."""
    return "".join(str(v or "").split())


def _raw_tail_after(seen, n_flat):
    """The part of `seen` after its first n_flat non-whitespace characters: what a clear removed when the box now
    holds a whitespace-blind prefix of n_flat characters."""
    count = 0
    for i, ch in enumerate(seen):
        if count == n_flat:
            return seen[i:].strip()
        if not ch.isspace():
            count += 1
    return ""


def _clear_composer(session, seen):
    """Empty the live composer for a person who asked for it (clear_draft). `seen` is the box's text the caller just
    matched against the person's draft. Returns (removed, left, why):
      - left == ''   : verified empty; removed is everything that was there (== seen).
      - left is None : no input box on screen to read (a menu opened); why 'unreadable'.
      - else         : the box still holds `left`; why 'changed' (the first read was not `seen`: no key was sent),
                       'grew' (a read was not a shrinking prefix of the one before: someone typing; no further key),
                       or 'budget' (too long to clear in the budget).
    removed is the part of `seen` the keys took out ('' when none did). Caller holds the pane lock and the send lock.
    Only C-u and BSpace are sent, one key per read, and only while each read is a whitespace-blind prefix of the read
    before it: the clear never removes a character the person did not see."""
    import time as _time
    deadline = _time.monotonic() + CLEAR_DRAFT_BUDGET_S
    seen = seen or ""

    def _read():
        raw = _capture_pane(session, lines=0, ansi=True) or ""
        if not _pane_has_composer(_strip_ansi(raw)):
            return None
        return _typed_on_prompt_line(raw) or ""

    def _removed(now):
        # what of `seen` is gone: everything after the longest whitespace-blind prefix the box still shares with it
        # (a read with new text after a kept prefix, or new text where the draft was, both count from the prefix)
        a, b = _flat_text(seen), _flat_text(now)
        n = 0
        while n < min(len(a), len(b)) and a[n] == b[n]:
            n += 1
        return _raw_tail_after(seen, n)

    now = _read()
    if now is None:
        return "", None, "unreadable"
    if _flat_text(now) != _flat_text(seen):
        return "", now, "changed"            # text landed since the person's draft was matched: nothing sent
    if not now:
        return "", "", None
    stalled = 0
    for _ in range(CLEAR_DRAFT_MAX_KEYS):
        if _time.monotonic() >= deadline:
            break
        changed = False
        for key in ("C-u", "BSpace"):
            _tmux("send-keys", "-t", _st(session), key)
            _time.sleep(CLEAR_DRAFT_STEP_WAIT_S)
            after = _read()
            if after is None:
                return _removed(now), None, "unreadable"      # at least this much went (the last read we had)
            if not _flat_text(now).startswith(_flat_text(after)):
                return _removed(after), after, "grew"
            if after == "":
                return seen.strip(), "", None
            if after != now:
                now, changed = after, True
                break                        # C-u took a row: C-u again
            # C-u at the start of an empty row of a multi-line draft does nothing: BSpace joins it to the row above
            # (the box reads the same: its rows are read joined), and the next C-u takes the row it joined.
        stalled = 0 if changed else stalled + 1
        if stalled >= CLEAR_DRAFT_STALL_ROUNDS:
            break                            # the keys stopped changing the box: not verified, stop rather than spin
    return _removed(now), now, "budget"


LOCK_OVERHEAD_S = 0.75                      # ~20 tmux forks under the lock (measured 14 ms each on the dev box, 2026-11-25:
#                                             ~0.3 s), two detector reads and the journal I/O; the rest is margin. A single
#                                             tmux call that hangs to its own 5 s timeout blows the budget whatever this says.
SUBMIT_WITNESS_S = ENTER_CHECK_WAIT_S[0] + ENTER_CHECK_WAIT_S[1] + CLEAR_WAIT_S

#: How long a person's interrupt waits for the composer after Escape, and how often it looks. The wait runs
#: under the pane lock AND the per-session send lock, so its cap is DERIVED from the lock budget: PANE_LOCK_WAIT_S
#: minus everything else a send sleeps under the lock (above, plus the ingest wait) and the overhead. Over that, a
#: concurrent sender (the router, a second person) times out as busy. With the defaults (8 s lock, 1 s ingest) the
#: cap is 0.75 s. The wait has a 0.25 s floor so an interrupt can still be asked for: with PANE_LOCK_WAIT_S below
#: 7.5 s that floor is over the budget, and a concurrent sender may see busy during an interrupt. The
#: Escape-to-composer latency has NOT been measured; a value too short shows up as interrupt_failed, never as a
#: wrong keystroke. A bad value falls back to the default instead of stopping the boot.
INTERRUPT_WAIT_MAX_S = max(0.25, PANE_LOCK_WAIT_S - (RATING_DISMISS_WAIT_S + INJECT_INGEST_WAIT_S + SUBMIT_WITNESS_S)
                           - LOCK_OVERHEAD_S)


def _interrupt_wait_s(raw, default=0.75):
    try:
        v = float(raw)
    except (TypeError, ValueError):
        return min(INTERRUPT_WAIT_MAX_S, default)
    if v != v:          # NaN
        return min(INTERRUPT_WAIT_MAX_S, default)
    return min(INTERRUPT_WAIT_MAX_S, max(0.25, v))


INTERRUPT_WAIT_S = _interrupt_wait_s(os.environ.get("WATCH_GATEWAY_INTERRUPT_WAIT", "0.75"))
INTERRUPT_POLL_S = 0.25


def _interrupt_turn(session):
    """Escape into a running turn (what handle_agent_interrupt does for the stop button), then wait up to
    INTERRUPT_WAIT_S for the spinner to leave the rows above the input box and the composer to accept input.
    Returns (sent, stopped): sent = the Escape keystroke reached the pane; stopped = the turn was seen to stop.
    The interrupt is recorded with the detector (mark_turn_interrupted) ONLY once the stop is seen, so a hook
    left at 'working' does not hold queued mail for its TTL, and a turn that ignored the Escape is never
    marked idle while it still runs (the stop button's handler cannot know; this one can)."""
    import time as _time
    r = _tmux("send-keys", "-t", _st(session), "Escape")
    if r.returncode != 0:
        return False, False
    for _ in range(max(1, int(INTERRUPT_WAIT_S / INTERRUPT_POLL_S))):
        _time.sleep(INTERRUPT_POLL_S)
        scr = _strip_ansi(_capture_pane(session, lines=0) or "")
        if scr and not _turn_above_composer(scr) and _pane_has_composer(scr):
            try:
                mark = getattr(_agent_status(), "mark_turn_interrupted", None)
                if callable(mark):
                    mark(session)
            except Exception:  # noqa: BLE001 — bookkeeping, never the gate
                pass
            return True, True
    return True, False


def _mid_turn_recheck(session, force=False, raw=None):
    """None when a pane mid-turn is still safe to type a person's words into, else {"why", "composer_text"?}. The
    gateway port of message-router.py claude_mid_turn_safe, read IMMEDIATELY before the keys:
      - the pane's hook says a permission is waiting (fresh), or
      - no composer on the visible screen (a menu or permission dialog replaces it), or
      - a stranded paste chip in the composer, or
      - typed text in the composer (dim ghosts excluded; force skips this one, as it does above).
    Any read failure counts as unsafe: the message is held, never typed blind. `raw` = a capture already taken
    (ANSI kept) to judge instead of a fresh one, so one look can answer several questions."""
    import time as _time
    try:
        read_hook = getattr(_agent_status(), "_read_hook_event", None)
        hook = read_hook(session) if callable(read_hook) else None
        if isinstance(hook, dict) and hook.get("state") == "waiting_permission":
            age = _time.time() - float(hook.get("ts") or 0)
            if age < MID_TURN_HOOK_WAITING_TTL_S:
                return {"why": "permission_pending"}
        if raw is None:
            raw = _capture_pane(session, lines=0, ansi=True)
        if raw is None:
            return {"why": "no_composer"}
        plain = _strip_ansi(raw)
        if not _pane_has_composer(plain):
            return {"why": "no_composer"}
        if "[Pasted" in _bottom_composer_rows(plain):
            return {"why": "stranded_chip", "composer_text": _typed_on_prompt_line(raw) or ""}
        typed = "" if force else (_typed_on_prompt_line(raw) or "")
        if typed:
            return {"why": "composer_text", "composer_text": typed}
    except Exception as e:  # noqa: BLE001 — a re-check that cannot read refuses, never types
        log.warning(f"mid-turn recheck failed for {session}: {e!r}")
        return {"why": "no_composer"}
    return None


def _client_attached(session) -> bool:
    """True when a client is attached to the pane, OR when tmux cannot say (fail closed): a person
    may be typing there, so nothing presses Enter or clears it."""
    r = _tmux("list-clients", "-t", _st(session))
    return r.returncode != 0 or bool((r.stdout or "").strip())


def _read_composer_typed(session):
    """For the startup reconcile: None = session not in tmux; 'ERROR:<why>' = could not read, or no
    composer on screen (a menu/permission prompt replaces it: nothing may be pressed, and the row
    stays as the only evidence of our text, codex R19); '' = an empty composer; else the composer's
    TYPED text (dim ghost suggestions excluded)."""
    if _tmux("has-session", "-t", f"={session}").returncode != 0:
        return None
    # A person attached to the pane may be typing: the reconcile presses nothing there. 'ERROR:'
    # keeps the row as evidence for the next start and reports it.
    if _client_attached(session):
        return "ERROR:a client is attached to this pane (or that could not be checked)"
    raw = _capture_pane(session, lines=0, ansi=True)
    if raw is None:
        return "ERROR:capture failed"
    if not _pane_has_composer(_strip_ansi(raw)):
        return "ERROR:no composer on screen (a menu or prompt replaces it)"
    typed = _typed_on_prompt_line(raw)
    return "ERROR:no prompt line on screen" if typed is None else typed


def _report_inject_reconcile(session, outcome, row):
    line = (f"[watch_gateway] inject-journal reconcile: {outcome} session={session} "
            f"typed_at={row.get('typed_at')} text_head={(row.get('text_head') or '')[:80]!r}")
    print(line, file=sys.stderr)
    if outcome in ("left-untouched", "unreadable"):
        try:
            sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
            from msg_store import MessageStore
            MessageStore().send(
                from_agent="watch-gateway", to_agent="gm", type="report", priority="high",
                subject=f"gateway restart: half-sent message in {session} needs a person ({outcome})",
                body=(f"{line}\nA message the gateway had typed but not entered when it last stopped "
                      "is still in that composer and was NOT submitted. It was left untouched."))
        except Exception as e:  # noqa: BLE001 — msg_store send only; the stderr line above stands
            print(f"[watch_gateway] reconcile report mail failed: {e}", file=sys.stderr)


def reconcile_inject_journal():
    """Startup, BEFORE the port binds: resolve injects a previous process typed but never entered."""
    def _enter(session):
        return _tmux("send-keys", "-t", _st(session), "Enter").returncode == 0
    return inject_journal.reconcile(_read_composer_typed, _enter, _report_inject_reconcile,
                                    lock=_pane_guard)


# ---------------------------------------------------------------------------
# Ghost-suggestion accept (spec 2026-08-15 §3b): POST /agent-suggest accepts the
# CLI-suggested ghost currently in an agent's composer and submits it. The keys
# sent are Tab+Enter only (no new text authority beyond /agent-message); the
# suggestion_text is COMPARE-ONLY. Fail-closed two-phase send: a stale/raced
# chip can only 409, never stomp the operator's typed input.
#
# Failure-residue note (F5): a Tab-accepted-but-unsubmitted composer (phase-B
# mismatch -> no Enter) reads to the detector as `stranded_input` and can draw
# an idle-stall-watchdog nudge — benign but noisy. Phase-C submit-verify mostly
# prevents it; a watchdog "stale composer" escalation on chip residue is NOT a
# new bug.
# ---------------------------------------------------------------------------

# Conservative accept->ingest wait, sized off the D-1 live probe (Tab=accept,
# ingest <=0.21s; Enter=submit ~0.28s). Use 0.3-0.5s before the phase-B verify.
SUGGEST_INGEST_WAIT_S = float(os.environ.get("WATCH_GATEWAY_SUGGEST_WAIT", "0.4"))
SUGGEST_AUDIT_PATH = os.environ.get(
    "WATCH_GATEWAY_SUGGEST_AUDIT",
    str(Path(__file__).resolve().parent.parent / "logs" / "agent-suggest-audit.jsonl"))


def _audit_suggest(record: dict):
    """Append a provenance row (F7). A submitted ghost is attributable to an
    'app-accepted suggestion', never mislabeled as the operator-typed (ghosts can
    fabricate consent language — reference_ghost_vs_typed_composer)."""
    try:
        p = Path(SUGGEST_AUDIT_PATH)
        p.parent.mkdir(parents=True, exist_ok=True)
        with open(p, "a") as f:
            f.write(json.dumps(record) + "\n")
    except OSError:
        pass


def _bottom_composer_typed(session):
    """Default-styled (TYPED) text of the bottom-most composer line on the
    VISIBLE screen. '' if the composer is empty/ghost-only; None if the detector
    style helper is unavailable (=> caller treats as unverifiable -> fail-closed)."""
    # composer_state is the ONE SGR-aware reader (gm ghost-suggestion commission).
    from scripts.composer_state import composer_text
    pre_raw = _capture_pane(session, lines=0, ansi=True) or ""
    return composer_text(pre_raw, runtime=None)  # typed text | "" empty/ghost | None unreadable


def _accepted_matches(typed, suggestion_text) -> bool:
    """Phase-B verify: the composer now holds the accepted suggestion as typed
    text with nothing extra. Ellipsis/prefix-tolerant — an over-wide ghost
    renders truncated on screen but accepts full (spec §3b.4b)."""
    t = (typed or "").strip().rstrip("…").rstrip(".").rstrip()
    if not t:
        return False
    s = (suggestion_text or "").strip()
    return t == s or s.startswith(t)


def suggest_accept(session, suggestion_text):
    """Cross-process pane lock around _suggest_accept_inner (pane_lock.py)."""
    with _pane_guard(session) as held:
        if not held:
            return 409, {"ok": False, "error": "another sender is typing into this pane"}
        return _suggest_accept_inner(session, suggestion_text)


def _suggest_accept_inner(session, suggestion_text):
    """Two-phase accept of the current ghost suggestion. Returns (status, body).
    Holds the per-session send mutex for the whole Tab->verify->Enter->verify
    sequence (F3). Fail-closed: any ambiguity -> refuse BEFORE Enter."""
    import time as _time
    with _session_send_lock(session):
        # (§3b.2) re-fetch the detector — must STILL be idle with the SAME ghost.
        st = _agent_status().get_agent_status(session)
        state = st.get("state") if isinstance(st, dict) else "unknown"
        ghost = (st.get("composer_ghost") or "") if isinstance(st, dict) else ""
        if state != "idle":
            _audit_suggest({"session": session, "suggestion_text": suggestion_text,
                            "ts": _time.time(), "outcome": "refused_not_idle",
                            "state": state, "source": "app-accepted suggestion"})
            return 409, {"ok": False, "error": "agent not idle",
                         "state": _STATE_MAP.get(state, state)}
        if not ghost or ghost != suggestion_text:
            _audit_suggest({"session": session, "suggestion_text": suggestion_text,
                            "ts": _time.time(), "outcome": "refused_stale_ghost",
                            "source": "app-accepted suggestion"})
            return 409, {"ok": False, "error": "suggestion changed or gone"}
        # (§3b.3) NEVER stomp typed input. idle+ghost already implies none by
        # construction (a typed composer reads as stranded_input, not idle); this
        # is belt-and-braces against a race between the detector fetch and now.
        typed = _bottom_composer_typed(session)
        if typed:
            _audit_suggest({"session": session, "suggestion_text": suggestion_text,
                            "ts": _time.time(), "outcome": "refused_typed_present",
                            "typed": typed[:120], "source": "app-accepted suggestion"})
            return 409, {"ok": False, "error": "composer has typed text",
                         "composer_text": typed[:120]}
        # (§3b.4a) Tab accepts the ghost into the composer (NOT a digit).
        r = _tmux("send-keys", "-t", _st(session), "Tab")
        if r.returncode != 0:
            _audit_suggest({"session": session, "suggestion_text": suggestion_text,
                            "ts": _time.time(), "outcome": "send_failed_tab",
                            "source": "app-accepted suggestion"})
            return 502, {"ok": False, "error": "tmux send-keys Tab failed"}
        _time.sleep(SUGGEST_INGEST_WAIT_S)
        # (§3b.4b) re-capture + verify; on mismatch STOP — no Enter (F1/F4). Worst
        # case = accepted-but-unsubmitted text the operator can see and edit, never a wrong
        # submit. A missing style helper -> '' -> mismatch -> refuse (fail-closed).
        accepted = _bottom_composer_typed(session) or ""
        if not _accepted_matches(accepted, suggestion_text):
            _audit_suggest({"session": session, "suggestion_text": suggestion_text,
                            "ts": _time.time(), "outcome": "refused_phaseb_mismatch",
                            "captured": accepted[:120], "source": "app-accepted suggestion"})
            return 409, {"ok": False, "error": "accept verify failed (no submit)",
                         "captured": accepted[:120]}
        # (§3b.4c) Enter + verified-submit (retry once — Enter-swallow hazard).
        marker = suggestion_text.strip().splitlines()[0][:40] if suggestion_text.strip() else ""
        for attempt in (1, 2):
            _tmux("send-keys", "-t", _st(session), "Enter")
            _time.sleep(0.8 if attempt == 1 else 1.6)
            pane = _strip_ansi(_capture_pane(session, lines=0) or "")
            comp = [ln for ln in pane.splitlines() if _is_prompt_line(ln)]
            last = comp[-1] if comp else ""
            still = bool(marker) and marker in last
            if "esc to interrupt" in pane or not still:
                _audit_suggest({"session": session, "suggestion_text": suggestion_text,
                                "ts": _time.time(), "outcome": "submitted",
                                "attempts": attempt, "source": "app-accepted suggestion"})
                return 200, {"ok": True, "submitted": True, "attempts": attempt}
        _audit_suggest({"session": session, "suggestion_text": suggestion_text,
                        "ts": _time.time(), "outcome": "unverified_submit",
                        "source": "app-accepted suggestion"})
        return 502, {"ok": False, "error": "unverified submit"}


# ---------------------------------------------------------------------------
# Menu-resume transport (app-watch-decision-surface §1a + AGY #1): the ledger's
# fire_resume delivers a menu answer as a KEYPRESS (direct) or a three-phase
# digit→text→Enter sequence (free_text) into the source pane. Sync functions —
# approval_resume imports them lazily (in-process from handle_answer via
# executor, out-of-process from the watchdog). Staleness: the CAPTURED question
# must still be the menu on screen, else the wrong menu would take the digit.
# ---------------------------------------------------------------------------

MENU_FIELD_OPEN_WAIT_S = float(os.environ.get("WATCH_GATEWAY_MENU_FIELD_WAIT", "0.8"))

# §1a classification — THE one place labels are classed (spec: "Classification
# lives in the BRIDGE (one place, not per-surface)"; for live pending_menu the
# gateway passthrough is that place, and menu-bridge.py imports this helper).
# Frozen AskUserQuestion built-in classes; live captures vary trailing period.
_FREE_TEXT_CLASSES = ("type something", "write-in", "write in", "custom answer", "other")
_CHAT_CLASS = "chat about this"


def _is_gemini_session(session: str) -> bool:
    if session.startswith("gemini-") or session.startswith("gemini_"):
        return True
    try:
        st = _agent_status().get_agent_status(session)
        if isinstance(st, dict) and st.get("process", {}).get("runtime") == "gemini":
            return True
    except Exception:
        pass
    return False


def _is_codex_session(session: str) -> bool:
    if session.startswith("codex-") or session.startswith("codex_"):
        return True
    try:
        st = _agent_status().get_agent_status(session)
        if isinstance(st, dict) and st.get("process", {}).get("runtime") == "codex":
            return True
    except Exception:
        pass
    return False


def _classify_input_kind(opt):
    """direct | free_text | chat for one option, by its (frozen AUQ) label."""
    label = str(opt.get("label", "")).strip().rstrip(".").lower()
    if any(label.startswith(c) for c in _FREE_TEXT_CLASSES) or label in _FREE_TEXT_CLASSES:
        return "free_text"
    if label == _CHAT_CLASS:
        return "chat"
    return "direct"


def stamp_input_kinds(menu):
    """Stamp input_kind onto each option of a pending_menu/bridge capture.
    Mutates + returns the menu (None-safe). direct | free_text | chat.

    Stamps the flat `options` AND every `parts[].options` (build-150 F-NB1): the
    client renders parts[].options for multi-part / multi-select menus, and those
    were previously UNSTAMPED -> defaulted to 'direct' -> the 'type something'
    free-text option rendered as a selectable toggle instead of a text box."""
    if not isinstance(menu, dict):
        return menu

    def _stamp_list(opts):
        for opt in (opts or []):
            if isinstance(opt, dict):
                opt["input_kind"] = _classify_input_kind(opt)

    _stamp_list(menu.get("options"))
    for part in (menu.get("parts") or []):
        if isinstance(part, dict):
            _stamp_list(part.get("options"))
    return menu


def _current_menu(session):
    st = _agent_status().get_agent_status(session)
    # Codex menus come from the detector (agent-status parse_pending_menu, runtime='codex'), stamped
    # answer_in_terminal. The fallback that used to sit here imported a codex_menu_parser module this
    # repo never shipped, inside a bare `except: pass`, so it silently did nothing (audit 2026-10-10).
    return st.get("pending_menu") if isinstance(st, dict) else None


# Normalize a menu question for identity: collapse whitespace, drop the visible truncation ellipsis.
# Shared with menu_bridge (menu_parse.q_norm), so the bridge's fill guard and these checks cannot drift.
_q_norm = _q_norm_shared


def _menu_matches(session, expect_question, menu=None):
    """Same-menu identity, VERSION-TOLERANT (P0 fix, v3 msg_667fb1b8 / the operator
    field-caught 07:24): the question-identity seam has two consumers on
    different deploy cadences (fresh-per-cron bridge vs this long-running
    process). Strict equality false-failed the instant a4137c218 changed the
    capture format — 'menu_gone' 6ms after the operator's tap. Identity is now
    normalized CONTAINMENT in either direction (an old tail-line capture is a
    substring of the new full-block capture, and vice versa), which stays
    correct across capture-format versions while still refusing a genuinely
    different menu. Never use strict equality across a deployable seam."""
    menu = _current_menu(session) if menu is None else menu
    if not menu:
        return False
    if expect_question:
        a = _q_norm(menu.get("question"))
        b = _q_norm(expect_question)
        if not a or not (a in b or b in a):
            return False
    return True


def _ledger_menu_matches(session, expect_question, menu=None):
    """_menu_matches for the LEDGER answer path (menu_resume_keypress / menu_resume_free_text).
    A live PERMISSION prompt is never the menu a ledger row expects: permission prompts are never
    bridged to the ledger (menu_bridge_core), and question containment would otherwise match an
    AskUserQuestion asking "Do you want to proceed?" to any of them and press its answer in (or,
    in a verify loop, press a second Enter = the highlighted "Yes"). Permission prompts are
    answered only via /agent-key, which checks what the device saw."""
    menu = _current_menu(session) if menu is None else menu
    if not menu or (isinstance(menu, dict) and menu.get("kind") == "permission"):
        return False
    return _menu_matches(session, expect_question, menu=menu)


# Wall-clock waits for the commit-verify loop (post-Enter). Mirrors the
# menu_resume_free_text phase-3 cadence: a quick check, then a longer one.
MENU_COMMIT_VERIFY_WAITS_S = (0.8, 1.6)


def menu_resume_keypress(session, key, expect_question=None, commit=True, card_menu=None):
    """Answer a still-present menu by option digit. Returns (ok, info);
    reason 'menu_gone' == the 409 class -> caller marks resolved_elsewhere.

    commit=True (the direct watch/app answer path): the digit SELECTS the
    option and Enter COMMITS it. Claude Code 2.1.260's AskUserQuestion footer
    reads 'Enter to select · ↑/↓ to navigate · Esc to cancel' (see fixture
    scripts/fixtures/chrome-2.1.260/decision_menu.pane.txt) — a bare digit only
    highlights, it does NOT submit. We send digit+Enter, then VERIFY the menu
    actually resolved before reporting success; an un-resolved menu returns
    reason 'unverified_submit' rather than a false 'delivered' (the silent
    no-op class that lost every direct menu answer on 2.1.260). gemini/codex
    already commit with Enter and keep their existing immediate-return contract.

    commit=False: digit-ONLY, no Enter, no verify. This is phase-1 of
    menu_resume_free_text — the digit must OPEN the option's 'Type something'
    text field WITHOUT committing; a blanket Enter would submit that option
    with an empty body (strictly worse than the original bug)."""
    if session not in _tmux_session_names():
        return False, {"reason": "no_session"}
    cur = _current_menu(session)            # ONE read: the same menu gates both checks below
    if isinstance(cur, dict) and cur.get("menu_family") == "codex":
        return _codex_menu_keypress(session, key, expect_question, first_read=cur, card_menu=card_menu)
    if not _ledger_menu_matches(session, expect_question, menu=cur):
        return False, {"reason": "menu_gone"}
    if _is_gemini_session(session) or _is_codex_session(session):
        r = _tmux("send-keys", "-t", _st(session), key, "Enter")
        if r.returncode != 0:
            return False, {"reason": "send_failed"}
        return True, {"sent": key}
    # Claude Code branch.
    if not commit:
        r = _tmux("send-keys", "-t", _st(session), key)   # open the field; do NOT commit
        if r.returncode != 0:
            return False, {"reason": "send_failed"}
        return True, {"sent": key}
    r = _tmux("send-keys", "-t", _st(session), key, "Enter")  # select + commit
    if r.returncode != 0:
        return False, {"reason": "send_failed"}
    import time as _time
    for attempt, wait_s in enumerate(MENU_COMMIT_VERIFY_WAITS_S, start=1):
        _time.sleep(wait_s)
        if not _ledger_menu_matches(session, expect_question):
            return True, {"sent": key, "verified": True, "attempts": attempt}
    return False, {"reason": "unverified_submit"}


def _codex_menu_keypress(session, key, expect_question, first_read=None, card_menu=None):
    """Answer a codex menu by its measured key contract (codex_menu_contract), under both send locks. The screen is
    read again under the locks; unless it is a known screen, still the expected question, with `key` answerable and
    its highlight readable, and (given `card_menu`, the card's own capture) the card's own screen and question,
    NO key is sent (reason answer_in_terminal / menu_gone / screen_moved). After the keys the answer is
    verified by effect: the question must leave the pane, else unverified_submit (never a false delivered)."""
    import codex_menu_contract
    import time as _time
    if first_read is not None and codex_menu_contract.keys_for(first_read, key) is None:
        return False, {"reason": "answer_in_terminal"}                # not answerable at all: no lock, no key
    with _pane_guard(session) as _pane_held:
        if not _pane_held:
            return False, {"reason": "busy", "phase": 0}
        with _send_lock_held(session) as _held:
            if not _held:
                return False, {"reason": "busy", "phase": 0}
            live = _current_menu(session)
            if not (isinstance(live, dict) and live.get("menu_family") == "codex"):
                return False, {"reason": "menu_gone"}
            if not _ledger_menu_matches(session, expect_question, menu=live):
                return False, {"reason": "menu_gone"}
            keys = codex_menu_contract.keys_for(live, key, card_menu=card_menu)
            if keys is None:
                return False, {"reason": "screen_moved"}              # fail-closed: zero keys, card back to pending
            r = _tmux("send-keys", "-t", _st(session), *keys)
            if r.returncode != 0:
                return False, {"reason": "send_failed"}
            for attempt, wait_s in enumerate(MENU_COMMIT_VERIFY_WAITS_S, start=1):
                _time.sleep(wait_s)
                if not _ledger_menu_matches(session, expect_question):
                    return True, {"sent": keys, "verified": True, "attempts": attempt}
            return False, {"reason": "unverified_submit", "sent": keys}


def menu_resume_free_text(session, key, text, expect_question=None):
    """Three-phase free_text answer (§1a): (1) digit opens the option's text
    field, (2) literal text inject, (3) Enter + verify the menu resolved.
    No idle-gate (the field is EXPECTED open) but composer-verify discipline
    holds: any unverified phase returns an honest failure, never a silent
    half-submit. Phase-1-ok/phase-2-fail leaves text in the composer — the
    stranded machinery surfaces that; we still report reason+phase here.

    All three phases run under BOTH send locks, pane lock first, as verified_inject and the /agent-key digit path
    take them (r64 review): unlocked, another typer (the router, a second answer, a key burst) could land between
    the digit and the words. Pane busy past PANE_LOCK_WAIT_S -> busy, nothing pressed. Callers run in executor
    threads (/agent-key) or approval_resume's beat, never holding either lock."""
    with _pane_guard(session) as _pane_held:
        if not _pane_held:
            return False, {"reason": "busy", "phase": 0}      # before the in-process lock: a busy pane never waits twice
        with _session_send_lock(session):
            return _menu_resume_free_text_locked(session, key, text, expect_question)


def _menu_resume_free_text_locked(session, key, text, expect_question=None):
    import time as _time
    # Phase-1 is digit-ONLY: OPEN the option's text field, do NOT commit
    # (commit=False). A blanket Enter here would submit the 'Type something'
    # option with an empty body. Phase-3 below does the Enter + verify.
    ok, info = menu_resume_keypress(session, key, expect_question, commit=False)
    if not ok:
        info.setdefault("phase", 1)
        return False, info
    _time.sleep(MENU_FIELD_OPEN_WAIT_S)          # let the text field open
    r = _tmux("send-keys", "-t", _st(session), "-l", text)
    if r.returncode != 0:
        return False, {"reason": "send_failed", "phase": 2}
    _time.sleep(INJECT_INGEST_WAIT_S)
    for attempt in (1, 2):
        r = _tmux("send-keys", "-t", _st(session), "Enter")
        if r.returncode != 0:
            return False, {"reason": "send_failed", "phase": 3}
        _time.sleep(0.8 if attempt == 1 else 1.6)
        if not _ledger_menu_matches(session, expect_question):
            return True, {"attempts": attempt}   # menu resolved — submit verified
    return False, {"reason": "unverified_submit", "phase": 3}


# A pick WITH a note on a Claude Code preview menu. Measured on 2.1.284 (lab, 2026-12-16): only a menu whose options
# carry previews offers notes; its side box reads "Notes: press n to add notes" until `n` opens the focused option's
# field ("Notes: Add notes on this design…"), typed text shows as "Notes: <text>", and Enter submits the pick with the
# note (the agent's tool result carries it as annotations[question].notes). A digit would submit with no note, so the
# cursor is moved with arrows.
MENU_NAV_SETTLE_S = 0.3
_NOTES_HINT = "press n to add notes"


def _cells(ch):
    """Terminal cells one character takes: 0 for a combining mark, ZWJ or variation selector, 2 for a wide one."""
    import unicodedata
    if unicodedata.category(ch) in ("Mn", "Me", "Cf") or 0xFE00 <= ord(ch) <= 0xFE0F:
        return 0
    return 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1


def _from_col(line, col):
    """The part of `line` drawn from terminal column `col` on; None when no character starts there."""
    w = 0
    for i, ch in enumerate(line):
        if w == col:
            return line[i:]
        if w > col:
            return None
        w += _cells(ch)
    return None


def _notes_line(pane_text):
    """The menu's own notes field: the text after "Notes:" in the column of the preview box's left edge, on the LAST
    such line below the box (the menu's last box, so text above the menu is never read: an agent's prose, a "Release
    notes:" question, a preview body inside the box). Box borders and spacing dropped. None when there is no box or no
    notes line.
    Measured shapes (fixtures auq_notes_*): wide panes draw "Notes: <note>"; a note too long for a narrow pane is
    drawn "Notes <head>…" with the colon alone on the next line in the same column (typed_narrow*), and that pair is
    the field too; a long note squeezes the option column, so option text can wrap down beside the field, left of its
    column (typed_squeezed, typed_beside). The field's column is the box's, which is why it is read by column."""
    import re
    lines = (pane_text or "").splitlines()
    bottoms = [i for i, line in enumerate(lines) if "\u2514\u2500" in line]
    if not bottoms:
        return None
    b = bottoms[-1]
    col = sum(_cells(ch) for ch in lines[b][:lines[b].index("\u2514\u2500")])
    found = None
    for i in range(b + 1, len(lines)):
        rest = _from_col(lines[i], col)
        if rest is None:
            continue
        m = re.match(r"Notes:(.*)$", rest)
        if not m:
            m = re.match(r"Notes (.*)$", rest)
            below = _from_col(lines[i + 1], col) if i + 1 < len(lines) else None
            if not m or below is None or below.rstrip() != ":":
                continue
        found = re.sub(r"\s+", " ", m.group(1).split("\u2502")[0]).strip()
    return found


def _notes_closed(pane_text):
    """The menu offers a notes field and it is not open yet: its notes line is the closed hint."""
    return (_notes_line(pane_text) or "").lower() == _NOTES_HINT


def _notes_field_open(pane_text):
    """`n` opened the field: the menu's notes line is there and is no longer the closed hint."""
    line = _notes_line(pane_text)
    return line is not None and line.lower() != _NOTES_HINT


def _note_text_key(text):
    """Text as compared on screen: no variation selectors, ZWJ or skin-tone modifiers (a terminal may draw or pad
    them differently), whitespace collapsed."""
    import re
    text = re.sub("[\ufe00-\ufe0f\u200d\U0001f3fb-\U0001f3ff]", "", text or "")
    return re.sub(r"\s+", " ", text).strip()


def _notes_footer(pane_text):
    """The menu footer's hints (its last lines, joined, as a narrow pane wraps it), or "" when it is not a preview
    menu's footer or a composer box is on screen (a menu replaces the composer; tmux can keep an old menu's rows under
    a new one). An unreadable screen gives ""."""
    lines = (pane_text or "").splitlines()
    tail = " ".join(line.strip() for line in lines[-6:] if line.strip())
    if "n to add notes" not in tail:
        return ""
    try:
        return "" if _agent_status()._find_chrome(lines) else tail
    except Exception:  # noqa: BLE001 -- unknown screen -> no footer
        return ""


def _notes_field_closed_on_screen(pane_text):
    """The preview menu is up and its footer says the notes field does NOT hold the typing (no "ctrl+g to edit")."""
    tail = _notes_footer(pane_text)
    return bool(tail) and "ctrl+g to edit" not in tail


def _notes_field_focused(pane_text):
    """The menu's notes field has the keys: the menu footer (its last lines, joined, as a narrow pane wraps it)
    offers both "n to add notes" and the field's own "ctrl+g to edit" hint (2.1.284: the hint shows only while the
    field holds the typing), and no composer box is on screen. A menu replaces the composer; after a submit tmux can
    keep the old menu's last rows under the new composer (lab, 80 columns), and those rows are not a field. An
    unreadable screen is not a field."""
    return "ctrl+g to edit" in _notes_footer(pane_text)


def _note_on_screen(pane_text, note):
    """The note is in the menu's notes field. Its head on the field line is the evidence (the box may cut a long
    note); a wide pane wraps a long note under the field until the box and the head scroll off the top, so while the
    field holds the typing its tail on screen is the evidence too."""
    key = _note_text_key(note)
    if key[:16] and key[:16] in _note_text_key(_notes_line(pane_text) or ""):
        return True
    return bool(key) and _notes_field_focused(pane_text) and key[-16:] in _note_text_key(pane_text)


def note_is_one_line(note):
    """A note the notes field can take: some words, on one line. Any control character (C0, DEL, C1) or Unicode line
    or paragraph separator is refused, since Enter in the field submits the pick."""
    import unicodedata
    if not isinstance(note, str) or not note.strip():
        return False
    return not any(unicodedata.category(c) in ("Cc", "Cs", "Zl", "Zp") for c in note)   # Cs: tmux cannot type it


def menu_resume_note(session, key, note, expect_question=None):
    """Answer option `key` with a note (the card's answer_text) on a Claude preview menu: arrows onto the option,
    `n` opens its notes field, the note typed literally, Enter submits pick + note. Every step is verified before the
    next (cursor on the option, field open, note on screen, then the menu gone); any miss is an honest failure with
    its phase, never a pick without its note. Both send locks are held, pane lock first, as menu_resume_free_text."""
    with _pane_guard(session) as _pane_held:
        if not _pane_held:
            return False, {"reason": "busy", "phase": 0}
        with _session_send_lock(session):
            return _menu_resume_note_locked(session, key, note, expect_question)


def _menu_resume_note_locked(session, key, note, expect_question=None):
    import time as _time
    if session not in _tmux_session_names():
        return False, {"reason": "no_session", "phase": 0}
    cur = _current_menu(session)
    if not _ledger_menu_matches(session, expect_question, menu=cur):
        return False, {"reason": "menu_gone", "phase": 0}
    if (not isinstance(cur, dict) or cur.get("menu_family") == "codex"
            or _is_gemini_session(session) or _is_codex_session(session)):
        return False, {"reason": "notes_unsupported", "phase": 0}

    def _key(k):
        return _tmux("send-keys", "-t", _st(session), k).returncode == 0

    arrows = []

    def _arrow(k):
        arrows.append(k)
        return _key(k)

    ok, info = _nav_cursor_to(key, read_fn=lambda: _current_menu(session), key_fn=_arrow,
                              settle_s=MENU_NAV_SETTLE_S)
    if not ok:
        return False, {**info, "phase": 1}
    if not arrows:
        # The cursor STARTED on this option. Claude Code 2.1.284 (lab, gm matrix msg_a3f944bd) sends a note on the
        # option the cursor started on as "(notes only)", with no pick; an arrow that lands on the option selects it.
        # So the cursor steps off and back, and must be on the option again.
        order = _part_option_ns(_current_menu(session) or {})
        if key not in order or len(order) < 2:
            return False, {"reason": "unverified_focus", "detail": "no neighbour to step to", "phase": 1}
        away, back = ("Down", "Up") if order.index(key) < len(order) - 1 else ("Up", "Down")
        for k in (away, back):
            if not _key(k):
                return False, {"reason": "send_failed", "phase": 1}
            _time.sleep(MENU_NAV_SETTLE_S)
            if k == away and _cursor_n(_current_menu(session) or {}) == key:
                # The step off did not land: the way back would leave the option as unselected as before.
                return False, {"reason": "unverified_focus", "detail": "round trip did not move", "phase": 1}
        if _cursor_n(_current_menu(session) or {}) != key:
            return False, {"reason": "unverified_focus", "detail": "round trip", "phase": 1}
    # `n` only where the menu itself offers a notes field (its closed hint below the options): on a screen without
    # one, `n` and the note would be keys for the menu (a digit in the note submits that option) or the composer.
    if not _notes_closed(_session_pane_text(session)):
        return False, {"reason": "no_notes_field", "phase": 2}
    if not _key("n"):
        return False, {"reason": "send_failed", "phase": 2}
    _time.sleep(MENU_FIELD_OPEN_WAIT_S)
    if not _ledger_menu_matches(session, expect_question):
        return False, {"reason": "menu_gone", "phase": 2}
    if not _notes_field_open(_session_pane_text(session)):
        return False, {"reason": "notes_field_closed", "phase": 2}
    r = _tmux("send-keys", "-t", _st(session), "-l", note)
    if r.returncode != 0:
        return False, {"reason": "send_failed", "phase": 3}
    _time.sleep(INJECT_INGEST_WAIT_S)
    pane = _session_pane_text(session)
    seen = _note_on_screen(pane, note)
    if not seen and _notes_field_closed_on_screen(pane):
        # The menu is up but its footer says the field no longer holds the typing: Enter would submit the pick
        # without its note (review of #947). Refused; the note's keys reached the screen, so no second try.
        return False, {"reason": "notes_field_closed", "phase": 3}
    if not seen and not _notes_field_focused(pane) and not _ledger_menu_matches(session, expect_question):
        return False, {"reason": "menu_gone", "phase": 3}
    # A note the field draws in a shape this reader does not know (gm msg_a3f944bd: two such shapes reached a live
    # seat) is still submitted: the field was seen open before the note was typed and the same menu (or the field
    # itself, when a long note scrolled the question off the top) is still up, so the note went into the field. Enter
    # sends pick + note, and note_seen=False tells the caller the screen proved nothing: the note is confirmed only
    # from the agent's answer (annotations.notes), never assumed. The pick counts as sent only once neither the menu
    # nor the field is on screen.
    for attempt in (1, 2):
        r = _tmux("send-keys", "-t", _st(session), "Enter")
        if r.returncode != 0:
            return False, {"reason": "send_failed", "phase": 4}
        _time.sleep(0.8 if attempt == 1 else 1.6)
        if not _ledger_menu_matches(session, expect_question) and not _notes_field_focused(_session_pane_text(session)):
            return True, {"attempts": attempt, "note": True, "note_seen": seen}
    return False, {"reason": "unverified_submit", "phase": 4}


# ---------------------------------------------------------------------------
# Contract B — permission "Respond-with-text" parity (DEC-1786882851 CONSENSUS).
# Native permission prompts answer by digit today; Claude Code offers a "No, and
# tell Claude what to do differently" option that accepts free text. This resolves
# that option by LABEL substring (never positional — positional would select "No"
# on a textless variant and dump the instruction into the live composer), then
# three-phase types the operator's instruction. Gated by PERM_RESPOND_ARMED (dry-run
# resolves + reports would-type, presses NO keys — disabled->arm discipline,
# mirrors MENU_SUBMIT_ARMED). Fail-closed with DISTINCT reasons (council Q3).
# ---------------------------------------------------------------------------
_PERM_TEXT_OPTION_MARKERS = ("tell claude", "differently")


def _perm_text_option_n(menu):
    """The option digit of the 'No, and tell Claude what to do differently'
    variant, matched by case-insensitive LABEL substring. None if no such option
    (a textless Yes/No prompt). Never positional (council Q2)."""
    for opt in (menu.get("options") or []):
        if not isinstance(opt, dict):
            continue
        label = str(opt.get("label", "")).lower()
        if any(m in label for m in _PERM_TEXT_OPTION_MARKERS):
            return opt.get("n")
    return None


def permission_respond(session, text, *, armed=False, read_fn=None, key_fn=None,
                       type_fn=None, gone_fn=None, settle_s=None, expect_digest=None):
    """Answer a native permission prompt with free-text instruction. Returns
    (ok, info). Fail-closed with DISTINCT reasons (council Q3):
      not_permission_prompt — target isn't a live permission prompt
      menu_gone             — prompt vanished before we could answer
      no_text_option        — this variant has no 'tell Claude differently' slot
      send_failed           — a low-level key/type send failed
      unverified_submit     — typed but the prompt didn't advance (phase 3)
      instance_mismatch     — `expect_digest` given and the prompt on screen now is
                              a different one (zero keys sent)
    Dry-run (armed False): resolve the option + report would_select/would_type,
    press ZERO keys. Pure over injectable fns for hermetic tests."""
    import time as _time
    settle_s = MENU_FIELD_OPEN_WAIT_S if settle_s is None else settle_s
    read_fn = read_fn or (lambda: _current_menu(session))
    key_fn = key_fn or (lambda k: _tmux("send-keys", "-t", _st(session), k).returncode == 0)
    type_fn = type_fn or (lambda t: _tmux("send-keys", "-t", _st(session), "-l", t).returncode == 0)
    menu = read_fn()
    if not isinstance(menu, dict):
        return False, {"reason": "menu_gone"}
    if menu.get("kind") != "permission":
        return False, {"reason": "not_permission_prompt"}
    question = menu.get("question") or ""
    if expect_digest is not None and \
            _perm_digest(session, question, menu.get("context") or "") != expect_digest:
        return False, {"reason": "instance_mismatch"}
    if gone_fn is None:
        # Gone = THIS prompt (by its digest: question + command) is no longer on screen. Matching
        # by question alone read the NEXT "Do you want to proceed?" prompt as this one still
        # waiting, and the retry Enter below would then approve it.
        _answered = _perm_digest(session, question, menu.get("context") or "")

        def gone_fn():
            now = read_fn()
            return not (isinstance(now, dict) and now.get("kind") == "permission"
                        and _perm_digest(session, now.get("question") or "",
                                         now.get("context") or "") == _answered)
    option_n = _perm_text_option_n(menu)
    if option_n is None:
        # FAIL-CLOSED, zero keystrokes — never guess an option on a textless prompt.
        return False, {"reason": "no_text_option", "question": question}

    if not armed:
        return True, {"armed": False, "dry_run": True, "option_n": option_n,
                      "would_select": option_n, "would_type": text,
                      "question": question}

    # ARMED: three-phase type under the caller's per-session lock (handler wraps).
    # phase 1: select the text option (digit opens its field).
    if not key_fn(option_n):
        return False, {"reason": "send_failed", "phase": 1}
    _time.sleep(settle_s)
    # phase 2: literal text.
    if not type_fn(text):
        return False, {"reason": "send_failed", "phase": 2}
    _time.sleep(INJECT_INGEST_WAIT_S)
    # phase 3: Enter + verify the prompt advanced (dismissed).
    for attempt in (1, 2):
        if not key_fn("Enter"):
            return False, {"reason": "send_failed", "phase": 3}
        _time.sleep(0.8 if attempt == 1 else 1.6)
        if gone_fn():
            _mark_instance_answered(session, question, menu.get("context") or "")   # ledger parity
            return True, {"armed": True, "option_n": option_n, "attempts": attempt}
    return False, {"reason": "unverified_submit", "phase": 3}


def _menu_on_submit_tab(menu):
    """True when the parsed menu shows the Submit tab is active — its option list
    collapses to a single 'Submit answers' control (verified live 2026-08-16)."""
    if not isinstance(menu, dict):
        return False
    opts = menu.get("options") or []
    return len(opts) == 1 and "submit" in str(opts[0].get("label", "")).lower()


def _menu_is_confirm(menu):
    """True when the parsed menu is a submit/confirm-shaped screen — ANY option is a
    'Submit answers' control. BROADER than `_menu_on_submit_tab` (which requires the
    list to collapse to exactly one option): the real 'Review your answers' screen
    also offers a 'Cancel' option, so it has two. Used to fail-closed BEFORE the
    Enter-confirm loop (congruence DEC-1787565310, AGY leg): a blind Enter on a
    still-live checkbox part (no 'submit' option) would toggle a preset / re-open a
    field, so drive the confirm chain ONLY once a submit control is on screen."""
    if not isinstance(menu, dict):
        return False
    return any("submit" in str(o.get("label", "")).lower()
               for o in (menu.get("options") or []))


def menu_capture_walk(session, *, read_fn=None, key_fn=None, settle_s=0.8,
                      max_parts=12):
    """ACTIVE multi-part capture (DEC-1786866488 §A, C1): press Right to page a
    multi-part AskUserQuestion, capturing each part, until the Submit tab is
    reached. This is the SEPARATE explicit entrypoint — the PASSIVE detector
    (get_agent_status) NEVER presses keys; only this gateway-invoked walk does,
    under the per-session lock so it can't race a concurrent walk/submit.

    Right is navigation-only (never Enter/digit — never mutates an answer).
    Bounded by max_parts; abort-on-anomaly (a read that no longer parses as the
    menu) serves what was captured with walk_complete False so clients fail-safe.
    Pure over read_fn (-> parsed pending_menu|None) / key_fn (sends one key)."""
    import time as _time
    read_fn = read_fn or (lambda: _current_menu(session))
    key_fn = key_fn or (lambda k: _tmux("send-keys", "-t", _st(session), k).returncode == 0)

    def _run():
        parts = []
        menu = read_fn()
        if not isinstance(menu, dict):
            return {"parts": [], "part_count": 0, "walk_complete": False,
                    "reason": "menu_gone"}
        # single-part (no more tabs to page): serve immediately.
        if not menu.get("multipart") and menu.get("walk_complete", True):
            return {"parts": list(menu.get("parts") or []),
                    "part_count": menu.get("part_count", 1), "walk_complete": True}
        # §1.1(b) condition 2 — MID-NAVIGATION GUARD. The CLIENT-triggered walk
        # (approval-page/watch hydration) actuates Right/Left on a LIVE pane the operator
        # may be driving. bridge_one already guards its own active-walk path; the
        # client walk must carry the equivalent 'parked on part-0' guard, or an
        # approval-page render would Right/Left over his live keys and its Left-
        # restore would land him where he didn't choose (D3/F11). With the §1.3
        # focus fix part_index is now RELIABLE, so a non-zero part_index means the operator
        # is mid-navigation -> abort-defer (walk_complete:false, serve fail-safe),
        # pressing ZERO keys. The next request retries once he's back on part 0.
        if menu.get("part_index", 0) != 0:
            return {"parts": [], "part_count": menu.get("part_count", 1),
                    "walk_complete": False, "reason": "not_on_part_zero"}
        # Drive by the KNOWN part_count (from the non-Submit tab count), NOT by
        # interpreting the Submit page: the real Submit tab is a CONFIRM page
        # ("Ready to submit your answers? / Submit answers / Cancel", TWO options),
        # so shape-sniffing it would wrap the tab bar forever (live E2E finding
        # 2026-08-16). Capture exactly `target` question-parts, pressing Right
        # between each. The passive parser can't read an absolute part index off a
        # question-name tab bar (no "k of M") — it emits index 0 for every part —
        # so the walk assigns its OWN sequential index by step.
        want = menu.get("part_count") or 1
        capped = min(want, max_parts)             # never Right past the safety bound
        rights, reason = 0, None
        for step in range(capped):
            if not isinstance(menu, dict):
                reason = "menu_gone"
                break
            if _menu_on_submit_tab(menu):        # early-out if we somehow reached it
                break
            cur = (menu.get("parts") or [None])[0]
            if isinstance(cur, dict):
                cur = dict(cur)
                cur["index"] = step               # authoritative sequential index
                # tab_label per-part BY POSITION: the parser can't tell which tab
                # is active from the stripped header (it labels every part with the
                # first tab), so attribute from tabs[step] — the non-Submit tabs in
                # order (v14 live E2E off-by-one nit 2026-08-16).
                _tabs = [t for i, t in enumerate(menu.get("tabs") or [])
                         if i != menu.get("submit_tab_index")]
                if step < len(_tabs):
                    cur["tab_label"] = _tabs[step]
                parts.append(cur)
            if step == capped - 1:
                break                             # captured the last part; don't Right off it
            if not key_fn("Right"):               # advance to the next part
                reason = "send_failed"
                break
            rights += 1
            if settle_s:
                _time.sleep(settle_s)
            menu = read_fn()
        # IDEMPOTENT: press Left back the same count so the menu is left on part 0
        # (a fresh client capture starts on part 0; the walk must not displace the
        # surface, and a re-run must yield the same — live E2E finding 2026-08-16).
        for _ in range(rights):
            key_fn("Left")
            if settle_s:
                _time.sleep(settle_s)
        # complete only if we captured ALL the wanted parts (part_count within the
        # bound); part_count > max_parts (or an abort) => incomplete + reason.
        complete = reason is None and len(parts) >= want
        out = {"parts": parts, "part_count": len(parts), "walk_complete": complete}
        if not complete:
            out["reason"] = reason or "max_parts_bound"
        return out

    lock = _session_send_lock(session)
    with lock:
        return _run()


def _part_current_checked(menu):
    """The set of currently-checked option n's on the menu's current part."""
    part = (menu.get("parts") or [None])[0] if isinstance(menu, dict) else None
    opts = (part or {}).get("options") or (menu.get("options") if isinstance(menu, dict) else []) or []
    return {o["n"] for o in opts if isinstance(o, dict) and o.get("checked")}


def _part_free_text_n(menu):
    """The option `n` of the current part's free-text row, or None. Matches the
    stamped input_kind first, else the free-text-class LABEL directly — covers
    Claude's "Type something" AND agy's "Write-in..." (F6) even on an unstamped
    capture (stamp_input_kinds may not have run on a raw hydration read)."""
    part = (menu.get("parts") or [None])[0] if isinstance(menu, dict) else None
    opts = (part or {}).get("options") or (menu.get("options") if isinstance(menu, dict) else []) or []
    for o in opts:
        if not isinstance(o, dict):
            continue
        if o.get("input_kind") == "free_text":
            return o.get("n")
        lab = str(o.get("label", "")).strip().rstrip(".").lower()
        if lab in _FREE_TEXT_CLASSES:          # "type something" | "write-in" | …
            return o.get("n")
    return None


# --- build-150 free-text-in-multi-select: cursor-nav injection (DEC-1787556508) ---
# Root cause (the operator on-device, F-NB3): pressing the free-text option's NUMBER toggles
# it but never MOVES the TUI cursor into its text field, so the typed text lands
# nowhere. The fix navigates the cursor onto the option, verifies focus, types,
# closes the field with a POSITIVE close-proof, THEN toggles presets. Every phase is
# fail-closed (no blind keys — a stray toggle digit into an open field is the hazard).

def _part_option_ns(menu):
    """Ordered option n's of the current on-screen part (top-to-bottom) — the
    axis for Down/Up cursor navigation."""
    part = (menu.get("parts") or [None])[0] if isinstance(menu, dict) else None
    opts = (part or {}).get("options") or (menu.get("options") if isinstance(menu, dict) else []) or []
    return [o.get("n") for o in opts if isinstance(o, dict) and o.get("n") is not None]


def _cursor_n(menu):
    """The currently-focused option n (the ❯ cursor / selected_n), or None."""
    return menu.get("selected_n") if isinstance(menu, dict) else None


def _part_options(menu):
    """The current on-screen part's option dicts."""
    part = (menu.get("parts") or [None])[0] if isinstance(menu, dict) else None
    opts = (part or {}).get("options") or (menu.get("options") if isinstance(menu, dict) else []) or []
    return [o for o in opts if isinstance(o, dict)]


def _part_is_multi(menu):
    """The current part is a checkbox (multi-select) part: a digit toggles a tick that a read can see."""
    part = (menu.get("parts") or [None])[0] if isinstance(menu, dict) else None
    return (part or {}).get("select") == "multi" or bool(isinstance(menu, dict) and menu.get("checkbox"))


def _toggle_verified(n, want_on, *, read_fn, key_fn, settle_s, polls=3):
    """Press digit `n` ONCE and read the pane back until its tick shows the wanted state (gm msg_d0e51e99).

    Never pressed twice: a slow pane that shows the first press late would have it undone by a second.
    A tick that is still wrong after `polls` reads fails closed with the digit named; nothing further is
    pressed, so the menu is left as it is for the durable fallback."""
    import time as _time
    if not key_fn(n):
        return False, {"reason": "send_failed", "n": n}
    for _ in range(max(1, polls)):
        if settle_s:
            _time.sleep(settle_s)
        menu = read_fn()
        if not isinstance(menu, dict):
            return False, {"reason": "menu_gone", "n": n}
        if (n in _part_current_checked(menu)) == want_on:
            return True, {}
    return False, {"reason": "toggle_not_landed", "n": n, "want_on": want_on}


def _review_answers(menu):
    """[(question, answers)] from Claude Code's "Review your answers" screen, which the parser keeps in `context`
    as "● <question>" then "→ <answers>". Either may wrap onto following lines (2.1.284 wraps a long answer, no
    "…"; captured 2026-12-02): a line that starts with neither marker continues the one before it. Empty when the
    screen has no such list."""
    out, q, a = [], None, None
    for ln in str((menu or {}).get("context") or "").splitlines():
        t = ln.strip()
        if not t:
            continue
        if t.startswith("●"):
            if q is not None and a is not None:
                out.append((q, a))
            q, a = t[1:].strip(), None
        elif t.startswith("→") and q is not None:
            a = t[1:].strip()
        elif a is not None:
            a = f"{a} {t}"
        elif q is not None:
            q = f"{q} {t}"
    if q is not None and a is not None:
        out.append((q, a))
    return out


def _review_line_matches(line, items):
    """The review's answer line shows exactly `items` (the ticked labels, then the own words), in any order.

    Not split on commas (PR #794 r2): a label or own words may hold a comma or a double quote, and 2.1.284 quotes
    some of them ("and a mango, then ..."). Instead every expected item is taken out of the line, longest first;
    what is left must be separators only (commas, quotes, spaces). A line the CLI cut with "…" must start the
    answer."""
    got = " ".join(str(line).replace('\\"', '"').split())
    want = [" ".join(str(i).split()) for i in items if str(i).strip()]
    if got.endswith("…"):
        head = got[:-1].rstrip()
        return any(", ".join(f.format(w) if "," in w or '"' in w else w for w in want).startswith(head)
                   for f in ("{}", '"{}"'))
    rest = got
    for w in sorted(want, key=len, reverse=True):
        i = rest.find(w)
        if i < 0:
            return False
        rest = rest[:i] + " " + rest[i + len(w):]
    return not re.sub(r'[\s,"]', "", rest)


def _review_mismatch(menu, expected):
    """None when every answered part on the review screen shows exactly what was asked for, else the first
    part that does not. A part the screen does not list (an older layout, no review list) is not asserted:
    the per-part read-backs already checked it."""
    review = _review_answers(menu)
    if not review:
        return None
    by_pos = len(review) == ((menu or {}).get("part_count") or len(review))   # the list is in part order
    for pi, exp in sorted(expected.items()):
        qn = _q_norm(exp.get("question"))
        hit = None
        if by_pos and pi < len(review) and qn and _q_norm(review[pi][0]) and \
                (_q_norm(review[pi][0]) in qn or qn in _q_norm(review[pi][0])):
            hit = review[pi][1]
        if hit is None:                                  # else: an exact question first, then containment
            hit = next((a for q, a in review if qn and _q_norm(q) == qn), None)
        if hit is None:
            hit = next((a for q, a in review if qn and _q_norm(q) and (_q_norm(q) in qn or qn in _q_norm(q))), None)
        if hit is None:
            continue
        items = list(exp.get("labels") or []) + ([exp["text"]] if exp.get("text") else [])
        if not _review_line_matches(hit, items):
            return {"part": pi, "want": items, "on_screen": hit}
    return None


def _free_text_value_present(menu, typed_text):
    """Positive-ingest signal: the typed text (head) now appears in the current
    part's option labels — the AUQ renders the entered value on the 'type
    something' row once it is accepted."""
    needle = (typed_text or "").strip()[:24].lower()
    if not needle:
        return False
    part = (menu.get("parts") or [None])[0] if isinstance(menu, dict) else None
    opts = (part or {}).get("options") or (menu.get("options") if isinstance(menu, dict) else []) or []
    return any(needle in str(o.get("label", "")).lower()
               for o in opts if isinstance(o, dict))


def _nav_cursor_to(target_n, *, read_fn, key_fn, settle_s, max_steps=16):
    """Move the AUQ cursor onto option `target_n` with Down/Up WITHIN the part
    (NOT Right — Right pages to another part). Re-reads a FRESH parse after each
    step (parts is always the 1-element current part; distance is never cached).
    Fail-closed (False, unverified_focus) if the cursor doesn't land."""
    import time as _time
    for _ in range(max_steps + 1):
        menu = read_fn()
        if not isinstance(menu, dict):
            return False, {"reason": "menu_gone"}
        cur = _cursor_n(menu)
        if cur == target_n:
            return True, {}
        order = _part_option_ns(menu)
        if cur is None or cur not in order or target_n not in order:
            return False, {"reason": "unverified_focus", "detail": "cursor/target off-part"}
        if not key_fn("Down" if order.index(target_n) > order.index(cur) else "Up"):
            return False, {"reason": "send_failed", "detail": "nav"}
        if settle_s:
            _time.sleep(settle_s)
    return False, {"reason": "unverified_focus"}


def _inject_part_free_text(target_n, text, *, read_fn, key_fn, type_fn, settle_s):
    """Steps 2-4 for ONE part's free text: navigate the cursor onto the free-text
    option (HARD focus-verify), OPEN+type, POSITIVELY prove the value ingested, then
    commit-without-dismissing by NAVIGATING AWAY (an arrow) — never Esc. Distinct
    fail-closed reason at every unverified phase; presses NO menu-dismissing key."""
    # ===================== AUQ KEYSTROKE FACTS — PROVEN BY EFFECT =====================
    # 2026-08-24, PRIVATE scratch AUQs iwd-gen2-ftscratch / iwd-gen2-ft2 (captured
    # after EVERY keystroke). Esc/Enter/arrow/digit semantics are EMPIRICAL — 56 green
    # UNIT tests never caught them:
    #  1. On the focused "Type something" row, `Enter` BOTH checks the box ([ ]->[✔])
    #     AND enters inline edit mode. One key does both (no separate open/digit step).
    #  2. Typed chars land INLINE, replacing the placeholder: the row renders "[✔] <text>".
    #  3. COMMIT WITHOUT DISMISSING = an ARROW key (Up/Down): it exits edit mode and the
    #     typed value PERSISTS as the checked answer; the menu stays fully alive.
    #     - `Esc` = "cancel" -> DISMISSES THE WHOLE MENU (gen1 armed run: menu_gone/
    #       post_close/freetext0). NEVER press it here.
    #     - a submit-`Enter` would fire the confirm chain. NEVER use it to commit text.
    #  4. Bare digits toggle presets by ABSOLUTE number, cursor-independent, and are NOT
    #     absorbed into the field once edit mode is exited (verified: "1" toggled opt1
    #     while "[✔] KTEXT" stayed intact). So the caller's digit toggles are safe AFTER
    #     this returns. Full e2e twice landed the free text in the resolved answer.
    # Supersedes DEC-1787556508's Esc "close-step". Effect-proof:
    #   .workspace/canary-r6/surface-test/freetext-keystroke-EFFECT-PROOF.md
    # =================================================================================
    import time as _time
    # (2) navigate the cursor onto the free-text option (Down/Up within the part).
    ok, info = _nav_cursor_to(target_n, read_fn=read_fn, key_fn=key_fn,
                              settle_s=settle_s)
    if not ok:
        return False, {**info, "phase": "nav_freetext"}
    # (3a) Enter OPENS the field + checks the row (one key, proven by effect).
    if not key_fn("Enter"):
        return False, {"reason": "send_failed", "phase": "open_field"}
    if settle_s:
        _time.sleep(settle_s)
    # (3b) type the answer literally -> lands inline on the row.
    if not type_fn(text):
        return False, {"reason": "send_failed", "phase": "type"}
    if settle_s:
        _time.sleep(settle_s)
    # (3c) POSITIVE-INGEST proof: the typed head now shows on the current part's row.
    menu = read_fn()
    if not isinstance(menu, dict):
        return False, {"reason": "menu_gone", "phase": "post_type"}
    if not _free_text_value_present(menu, text):
        return False, {"reason": "free_text_not_ingested", "phase": "post_type"}
    # (4) COMMIT WITHOUT DISMISSING: an arrow exits edit mode; value persists. NOT Esc.
    #     GEOMETRY-AWARE direction (congruence DEC-1787565310, both peers): use Up
    #     normally, but Down when the free-text row is the TOP option — where Up is a
    #     no-op that would leave edit mode OPEN. Derived from the current part's order.
    order = _part_option_ns(menu)
    commit_key = "Down" if (order and order[0] == target_n) else "Up"
    if not key_fn(commit_key):
        return False, {"reason": "send_failed", "phase": "commit"}
    if settle_s:
        _time.sleep(settle_s)
    # (4b) POSITIVE close-proof requires BOTH signals (congruence DEC-1787565310):
    #   (i) the cursor actually MOVED OFF the free-text row -> edit mode is EXITED, so
    #       a subsequent preset digit toggle can't be absorbed into a still-open field
    #       (value-presence alone would falsely pass while the field stayed open); and
    #   (ii) the typed value SURVIVED. Menu must still be present. Else fail-closed.
    menu = read_fn()
    if not isinstance(menu, dict):
        return False, {"reason": "menu_gone", "phase": "post_commit"}
    if _cursor_n(menu) == target_n:
        return False, {"reason": "free_text_edit_not_exited", "phase": "post_commit"}
    if not _free_text_value_present(menu, text):
        return False, {"reason": "free_text_lost_on_commit", "phase": "post_commit"}
    return True, {"free_text_n": target_n, "committed": True, "commit_key": commit_key}


def _own_words_field_has_keys(pane_text):
    """A question's own-words row holds the typing: the menu footer (its last lines, joined, as a narrow pane wraps
    it) offers "Esc to cancel" AND the field's "ctrl+g to edit" hint, and no composer box is on screen. Claude Code
    2.1.284 shows that hint only while the cursor sits on the own-words row; an unreadable screen is not a field."""
    lines = (pane_text or "").splitlines()
    tail = " ".join(line.strip() for line in lines[-6:] if line.strip())
    if "Esc to cancel" not in tail or "ctrl+g to edit" not in tail:
        return False
    try:
        return not _agent_status()._find_chrome(lines)
    except Exception:  # noqa: BLE001 -- unknown screen -> not a field
        return False


def _row_holds_words(menu, target_n, text):
    """The own-words row itself (option `target_n` of the current part) shows the words' head, and is no longer the
    "Type something." placeholder. Any other row matching ("No" in "No map") is not evidence."""
    needle = " ".join((text or "").split())[:24].lower()
    if not needle or not isinstance(menu, dict):
        return False
    part = (menu.get("parts") or [None])[0]
    opts = (part or {}).get("options") or menu.get("options") or []
    row = next((o for o in opts if isinstance(o, dict) and str(o.get("n")) == str(target_n)), None)
    label = " ".join(str((row or {}).get("label", "")).split()).lower()
    return bool(row) and label.rstrip(".") not in _FREE_TEXT_CLASSES and needle in label


def _type_single_select_own_words(pi, target_n, text, *, read_fn, key_fn, type_fn, pane_fn, settle_s):
    """Own words for ONE single-select part (Claude Code 2.1.284, lab 2026-12-17, after a live
    card declined): the cursor on the "Type something." row IS the field, so the words are typed straight in, and
    Enter with words in the field answers the part and moves to the next tab. Enter on the EMPTY row declines the
    whole AskUserQuestion ("User declined to answer questions"), and the typing then lands in the seat's composer:
    so no Enter is pressed before the words, and nothing is typed until the footer shows the field has the keys."""
    import time as _time
    first = read_fn()
    if isinstance(first, dict) and (first.get("part_count") or 1) < 2:
        # One question: the commit Enter would SUBMIT the menu, not move to a next part. Answered over the card's
        # own route (a pick or words for one question), never this replay.
        return False, {"reason": "single_part_own_words", "phase": f"freetext{pi}"}
    ok, info = _nav_cursor_to(target_n, read_fn=read_fn, key_fn=key_fn, settle_s=settle_s)
    if not ok:
        return False, {**info, "phase": f"nav_freetext{pi}"}
    menu = read_fn()
    if not isinstance(menu, dict) or _cursor_n(menu) != target_n or not _own_words_field_has_keys(pane_fn()):
        # Nothing typed, no Enter: the row is not holding the keys (another build, a redraw, a menu that moved).
        return False, {"reason": "own_words_field_not_focused", "phase": f"freetext{pi}"}
    if not type_fn(text):
        return False, {"reason": "send_failed", "phase": f"type{pi}"}
    if settle_s:
        _time.sleep(settle_s)
    menu = read_fn()
    if not isinstance(menu, dict):
        return False, {"reason": "menu_gone", "phase": f"post_type{pi}"}
    if _cursor_n(menu) != target_n or not _row_holds_words(menu, target_n, text):
        return False, {"reason": "free_text_not_ingested", "phase": f"post_type{pi}"}
    q_before = _q_norm(menu.get("question"))
    if not key_fn("Enter"):
        return False, {"reason": "send_failed", "phase": f"commit{pi}"}
    if settle_s:
        _time.sleep(settle_s)
    menu = read_fn()
    if not isinstance(menu, dict):
        return False, {"reason": "menu_gone", "phase": f"post_commit{pi}"}
    _ts = menu.get("tab_state") if isinstance(menu.get("tab_state"), list) else []
    # Only an explicit unanswered marker counts against it; an ambiguous one (None) is not asserted, as at confirm.
    tab_unanswered = pi < len(_ts) and isinstance(_ts[pi], dict) and _ts[pi].get("answered") is False
    moved_on = (_menu_is_confirm(menu) or _menu_on_submit_tab(menu)
                or (menu.get("part_index") or 0) != pi or _q_norm(menu.get("question")) != q_before)
    if not moved_on or tab_unanswered:
        # Still on this part, or its tab still reads unanswered: the words did not answer it.
        return False, {"reason": "own_words_not_committed", "phase": f"post_commit{pi}"}
    return True, {"free_text_n": target_n, "committed": True, "commit_key": "Enter"}


# --- F6: agy/Gemini native multi-select ANSWER contract (2026-08-24) ----------
# PROVEN BY EFFECT on a private agy scratch (iwd-f6-agy); full proof:
#   .workspace/canary-r6/surface-test/f6-agy-answer-contract-EFFECT-PROOF.md
# agy's contract differs from Claude's AUQ (which menu_batch_submit implements):
#   * toggle a preset = SPACE on the focused row (option NUMBER also toggles+jumps);
#   * write-in text   = nav onto the "Write-in..." row -> ENTER opens an edit field
#     ("Your answer:") -> TYPE (direct-type withOUT the Enter is dropped);
#   * SUBMIT the whole menu = ENTER (one key; agy has NO Submit tab / confirm chain);
#   * ORDER: toggle ALL presets FIRST, THEN the write-in — once the edit field is
#     open, space/number/nav keys type into the field instead of toggling.
# The Claude path FAILS on agy (F6): it toggles by number then hunts a Submit tab via
# Right/confirm-chain agy lacks, and its free-text path presses an ARROW to commit,
# which on agy navigates AWAY from the write-in without committing + never presses the
# final Enter -> "Couldn't submit". Every phase here is fail-closed; no key is pressed
# that could dismiss without submitting.

def _agy_menu_gone(menu):
    """True when the agy menu has resolved (left the screen / no longer parses as a
    live options menu)."""
    return not isinstance(menu, dict) or menu.get("kind") not in ("options", "yes_no")


def _session_pane_text(session):
    """Raw pane text of the session (ANSI-stripped) — used to verify the agy
    write-in value, which renders on a "Your answer:" line the menu parser does
    NOT fold into the options dict."""
    cp = _tmux("capture-pane", "-p", "-t", _st(session))
    return cp.stdout if getattr(cp, "returncode", 1) == 0 else ""


def _agy_writein_field_text(pane_text):
    """The text agy has entered into the OPEN write-in edit field — the content of
    the 'Your answer:' region ONLY (F6 congruence DEC-1787608678, both legs): an
    UNanchored whole-pane substring scan false-positives when the write-in value
    coincides with an option label / the question text, submitting a half-answered
    menu. Anchor the ingest proof to the field. Returns the joined text AFTER the
    'Your answer:' marker (its inline remainder + following non-chrome lines) up to
    the footer / a blank, lowercased; '' if the field marker isn't present."""
    lines = (pane_text or "").splitlines()
    out, capturing = [], False
    for ln in lines:
        s = ln.rstrip()
        low = s.strip().lower()
        if not capturing:
            idx = low.find("your answer:")
            if idx != -1:
                capturing = True
                rest = s.strip()[idx + len("your answer:"):].strip()
                if rest:
                    out.append(rest)
            continue
        if not s.strip():
            break                                  # blank ends the field region
        if any(h in low for h in ("enter submit", "esc ", "↑/↓", "navigate",
                                   "esc to cancel")):
            break                                  # footer chrome ends it
        out.append(s.strip())
    return " ".join(out).lower()


def menu_submit_agy(session, *, answers, armed=False, read_fn=None, key_fn=None,
                    type_fn=None, settle_s=0.8, text_present_fn=None):
    """Submit a SINGLE-part agy/Gemini native multi-select by its own contract.
    answers = the SAME batch shape as menu_batch_submit ([{part, ns, text?}]); only
    part 0 is used (agy renders one 'Question 1/1' at a time). DRY-RUN by default.
    text_present_fn(text)->bool proves the write-in value ingested (agy shows it on
    a 'Your answer:' line, NOT in the parsed options); defaults to a raw pane scan."""
    import time as _time
    read_fn = read_fn or (lambda: _current_menu(session))
    key_fn = key_fn or (lambda k: _tmux("send-keys", "-t", _st(session), k).returncode == 0)
    type_fn = type_fn or (
        lambda txt: _tmux("send-keys", "-t", _st(session), "-l", txt).returncode == 0)
    if text_present_fn is None:
        def text_present_fn(t):
            # ANCHORED to the 'Your answer:' field (F6 congruence): an unanchored
            # whole-pane scan false-positives when the write-in value matches an
            # option label / question text, submitting a half-answered menu.
            needle = (t or "").strip()[:32].lower()
            if not needle:
                return False
            return needle in _agy_writein_field_text(_session_pane_text(session))
    ans = next((a for a in (answers or []) if isinstance(a, dict)
                and a.get("part", 0) == 0), (answers or [{}])[0] if answers else {})
    text = ans.get("text")

    def _run():
        menu = read_fn()
        if not isinstance(menu, dict):
            return False, {"reason": "menu_gone"}
        ft_n = _part_free_text_n(menu)                 # the "Write-in..." row n
        want = set(ans.get("ns") or [])
        want.discard(ft_n)                             # write-in is typed, never toggled
        have = _part_current_checked(menu)
        have.discard(ft_n)
        delta = sorted(want ^ have)                    # preset rows needing a toggle
        if not armed:
            return True, {"would_submit": True, "dry_run": True, "family": "agy",
                          "plan": {"toggle": delta, "text": text or None,
                                   "free_text_n": ft_n, "submit": "Enter"}}

        # (1) toggle preset DELTA — nav onto each row, SPACE. BEFORE any write-in edit.
        for n in delta:
            ok, info = _nav_cursor_to(n, read_fn=read_fn, key_fn=key_fn, settle_s=settle_s)
            if not ok:
                return False, {**info, "phase": f"nav_toggle{n}"}
            if not key_fn("Space"):
                return False, {"reason": "send_failed", "phase": f"toggle{n}"}
            if settle_s:
                _time.sleep(settle_s)
            m2 = read_fn()                             # verify the row flipped as intended
            if not isinstance(m2, dict):
                return False, {"reason": "menu_gone", "phase": f"post_toggle{n}"}
            now_checked = n in _part_current_checked(m2)
            if now_checked != (n in want):
                return False, {"reason": "toggle_unverified", "phase": f"toggle{n}",
                               "detail": f"n={n} checked={now_checked} want={n in want}"}

        # (2) write-in: nav onto the Write-in row -> Enter (open edit) -> type -> verify.
        if text:
            if ft_n is None:
                return False, {"reason": "no_free_text_option", "phase": "text"}
            ok, info = _nav_cursor_to(ft_n, read_fn=read_fn, key_fn=key_fn, settle_s=settle_s)
            if not ok:
                return False, {**info, "phase": "nav_writein"}
            if not key_fn("Enter"):                    # OPEN the write-in edit field
                return False, {"reason": "send_failed", "phase": "open_writein"}
            if settle_s:
                _time.sleep(settle_s)
            if not type_fn(text):                      # type into the open field
                return False, {"reason": "send_failed", "phase": "type"}
            if settle_s:
                _time.sleep(settle_s)
            # POSITIVE-ingest proof: the value shows on agy's "Your answer:" line
            # (raw pane), and the menu must still be present (not submitted early).
            if _agy_menu_gone(read_fn()):
                return False, {"reason": "menu_gone", "phase": "post_type"}
            if not text_present_fn(text):
                return False, {"reason": "writein_not_ingested", "phase": "post_type"}

        # (3) SUBMIT = a SINGLE Enter, then POLL for the async resolve — NO second
        # Enter. agy processes the submit asynchronously ("Thinking…" for several
        # seconds), so the old 2-attempt×settle window false-negatived (the menu DID
        # submit but wasn't gone YET -> 'unverified_submit' -> 502 -> the app's
        # "Couldn't submit — answer in the terminal" while the answer actually
        # landed, the operator 2026-08-24). A blind second Enter also leaked into agy's
        # composer. Press once; poll patiently up to ~20s (client HTTP timeout=60s).
        if not key_fn("Enter"):
            return False, {"reason": "send_failed", "phase": "submit"}
        max_polls = 25                          # ~20s at settle_s=0.8; 0 in unit tests
        for i in range(1, max_polls + 1):
            if settle_s:
                _time.sleep(settle_s)
            if _agy_menu_gone(read_fn()):
                return True, {"submitted": True, "family": "agy", "polls": i,
                              "toggled": delta, "wrote": bool(text)}
        return False, {"reason": "unverified_submit", "phase": "submit", "family": "agy"}

    with _session_send_lock(session):
        return _run()


# --- multi-part DOUBLE-ADVANCE fix (§1.1b Stage-2, the operator on-device 2026-08-26) --------
# The old menu_batch_submit ARMED replay blind-pressed Right after each part. A
# SINGLE-SELECT part AUTO-ADVANCES the tab on selection, so the blind Right advanced a
# SECOND time and SKIPPED the next part, landing on the Review screen (which
# _menu_on_submit_tab missed — Review has TWO options, not one). The loop then processed
# Review as a phantom part -> 502 {no_free_text_option, phase:text2} and, worse, would
# have submitted the skipped part BLANK. Fix: navigate to the EXPECTED part_index with
# identity verification (the _on_original_part philosophy applied to forward nav), never
# blind-advance, and gate Submit on a POSITIVE all-parts-answered assertion.

def _nav_to_part(target_pi, *, read_fn, key_fn, settle_s, max_steps=24):
    """Move the multi-part tab bar to `part_index == target_pi`, VERIFIED per read.
    Right when the current index is below target; Left when above (or on the
    confirm/Review screen, whose index is >= part_count). Re-reads a FRESH parse after
    each step — never blind-advances, so a single-select auto-advance can't desync it.
    Fail-closed (False, reason) if it can't land."""
    import time as _time
    for _ in range(max_steps + 1):
        menu = read_fn()
        if not isinstance(menu, dict):
            return False, {"reason": "menu_gone"}
        on_confirm = _menu_is_confirm(menu) or _menu_on_submit_tab(menu)
        # A question part with no explicit part_index is on its first/only part (single-
        # part menus omit it); default to 0 so single-part nav lands without a stray key.
        cur = menu.get("part_index")
        if cur is None and not on_confirm:
            cur = 0
        if not on_confirm and cur == target_pi:
            return True, {}
        step = "Left" if (on_confirm or (isinstance(cur, int) and cur > target_pi)) else "Right"
        if not key_fn(step):
            return False, {"reason": "send_failed", "detail": f"nav_{step.lower()}"}
        if settle_s:
            _time.sleep(settle_s)
    return False, {"reason": "nav_unverified", "detail": f"could not reach part {target_pi}"}


def _nav_to_confirm(*, read_fn, key_fn, settle_s, max_steps=24):
    """Advance (Right-only) to the confirm/Review or Submit screen, VERIFIED per read.
    Stops the instant a submit control is on screen so the caller's confirm chain can
    drive Enter — never blind-Enters a live question part."""
    import time as _time
    for _ in range(max_steps + 1):
        menu = read_fn()
        if not isinstance(menu, dict):
            return True, {"gone": True}
        if _menu_is_confirm(menu) or _menu_on_submit_tab(menu):
            return True, {}
        if not key_fn("Right"):
            return False, {"reason": "send_failed", "detail": "nav_confirm"}
        if settle_s:
            _time.sleep(settle_s)
    return False, {"reason": "nav_unverified", "detail": "no confirm screen reached"}


# --- ns SHAPE GUARD (pre-actuation) ----------------------------------------
# `key_fn` below is `tmux send-keys` WITHOUT `-l`, so tmux INTERPRETS KEY NAMES:
# "Escape", "C-c" and "q" are real keys, not text. The armed replay feeds every
# element of a part's `ns` straight into it. The "is this a captured option"
# check lives in `_validate_batch_answer`, which is reached only inside
# `durable_first_batch_submit` and only AFTER the durable row lookup succeeds --
# so `handle_agent_key`'s legacy `no_durable_row` leg, which calls
# `menu_batch_submit` directly, validated NOTHING. Demonstrated 2026-10-05:
# ns=["Escape","C-c"] sent both to the pane, i.e. an interrupt into an agent's turn.
#
# So the shape check belongs in the PRIMITIVE, not in one caller: an `ns` element
# is a SINGLE option digit 1-9 (the `ALLOWED_AGENT_KEYS` alphabet). Anything else
# is refused before a single key is pressed, in dry-run as well as armed -- a
# dry-run that reports a plan for a malformed batch teaches a client its payload
# is fine and fails only once armed.
#
# This is a SHAPE gate, not an identity gate: it cannot tell option 3 from a
# captured option 3. `_validate_batch_answer` still does that on the durable path.
_NS_SHAPE_RE = re.compile(r"\A\d{1,2}\Z")      # mirrors agent-status._MENU_OPT_RE's \d{1,2}


def _normalize_ns(answers):
    r"""(normalized_answers, bad) -- `bad` describes the first unusable `ns` element, or None.

    TWO distinct refusals, because they are two different facts:

    `bad_ns_shape` -- the element is not 1-2 ASCII digits. This is the SECURITY gate: it is
    what stops "Escape", "C-c" and "q" from reaching `key_fn`, which is `send-keys` WITHOUT
    `-l` and therefore interprets key NAMES.

    The 2-digit case is NOT decided here, because it is FAMILY-DEPENDENT: see
    `_digit_pressable_ns` below. This function is family-independent on purpose -- a key
    NAME must never reach `key_fn` on either family, since `menu_submit_agy`'s sender is
    equally non-literal.

    Ints are accepted and normalized to str: the parser emits string `n`s, so an int `n`
    would also miss `_part_current_checked`'s string set and be pressed TWICE by the
    `want ^ have` delta.

    SHAPE only -- it cannot tell option 3 from a CAPTURED option 3. Identity is enforced
    per part against the freshly-read pane (see `_ns_on_part`) and, on the durable path,
    by `_validate_batch_answer`.
    """
    out = []
    for a in (answers or []):
        if not isinstance(a, dict):
            out.append(a)
            continue
        ns = a.get("ns")
        if ns is None:
            out.append(a)
            continue
        if not isinstance(ns, list):
            return None, {"part": a.get("part"), "why": "ns must be a list",
                          "reason": "bad_ns_shape"}
        norm = []
        for n in ns:
            if isinstance(n, bool):          # bool is an int subclass; never an option
                return None, {"part": a.get("part"), "n": n, "reason": "bad_ns_shape",
                              "why": "not an option number"}
            if isinstance(n, int):
                n = str(n)
            if not isinstance(n, str) or not _NS_SHAPE_RE.match(n):
                return None, {"part": a.get("part"), "n": n, "reason": "bad_ns_shape",
                              "why": "not an option number (1-2 digits)"}
            norm.append(n)
        b = dict(a)
        b["ns"] = norm
        out.append(b)
    return out, None


def _ns_on_part(want, menu):
    """IDENTITY gate at replay time: every wanted `n` must be an option actually on the
    part now on screen. The shape gate cannot do this, and `_validate_batch_answer` runs
    only on the durable path -- so without this a caller reaching the primitive directly
    could toggle a digit that is not an option of this part at all. Returns the offending
    `n`, or None."""
    on_part = set(_part_option_ns(menu) or [])
    for n in sorted(want):
        if n not in on_part:
            return n
    return None


def _digit_pressable_ns(answers):
    """The first `ns` element a DIGIT PRESS cannot select, or None.

    FAMILY-DEPENDENT, which is why it is not in `_normalize_ns`. The Claude AUQ replay
    selects an option by pressing its number, so option "10" -- a real captured option,
    since the parser's `_MENU_OPT_RE` is two-digit-capable -- cannot be selected:
    `key_fn("10")` would press `1` then `0`. The agy family does NOT press digits at all
    (`menu_submit_agy` uses `_nav_cursor_to` + Space), so a 2-digit option is perfectly
    selectable there and must NOT be refused.

    I got this wrong twice in the same guard. First with a flat 1-9 alphabet, which called a
    legitimate option 10 malformed -- a nine-option ceiling smuggled in as a safety fix.
    Then by refusing 2-digit options for EVERY family before the agy dispatch, which broke
    agy menus that the agy replay would have answered correctly. The lesson both times: a
    refusal has to be justified by the mechanism that would actually run.
    """
    for a in (answers or []):
        if not isinstance(a, dict):
            continue
        for n in (a.get("ns") or []):
            if isinstance(n, str) and len(n) > 1:
                return {"part": a.get("part"), "n": n,
                        "why": "a 2-digit option cannot be selected by a digit press"}
    return None


def menu_batch_submit(session, *, answers, armed=False, read_fn=None, key_fn=None,
                      type_fn=None, settle_s=0.8, max_parts=12, text_present_fn=None,
                      expect_questions=None, pane_fn=None):
    """IDENTITY (expect_questions): {part_index: question} from the DURABLE ANCHOR the
    answer was drafted against. When supplied, the replay proves it is answering that menu
    before it presses anything for a part, and proves the tab bar has not changed before the
    submit Enter.

    Why it is opt-in rather than always-on: `/agent-key`'s legacy `no_durable_row` leg has
    NO anchor, so it has no stored questions to check against. There identity is pane-derived
    by construction and `_ns_on_part` remains the only gate. A `None` default is therefore
    deliberate, not a hole.

    THAT LAST SENTENCE IS A PRECONDITION, NOT AN ASIDE: the `None` default is safe only
    where `_ns_on_part` EXISTS to cover the no-anchor leg. Do not carry this reassurance
    into a tree that lacks it -- measured 2026-10-06, the live fleet copy of this file had
    `menu_batch_submit` but none of `_ns_on_part` / `_normalize_ns` / `_digit_pressable_ns`,
    so there the `None` default WAS closer to a hole than this paragraph implies. If you are
    porting this function, port `_ns_on_part` with it or know that you have not yet bought
    the guarantee described here. (orchestra-builder-g72 found this; the two trees diverge --
    see docs/rfcs/0001-repo-topology.md.)

    WHY THE TWO CHECKS DIFFER. Per-part, the question is compared by normalized CONTAINMENT
    either direction (`_q_norm`, the `_menu_matches` semantics) -- never equality, which is
    the documented P0 that refused the operator's answer 6ms after his tap when a capture
    format changed. At the CONFIRM screen the question cannot be used at all: that screen
    parses as "Ready to submit your answers?", never the part question, so a question check
    there would mismatch on EVERY healthy submit and divert all of them to the durable
    fallback -- a guard that fires on every success is an outage, not a guard. The confirm
    screen DOES render `tabs` and `part_count`, and `_parse_tab_header` strips every state
    marker from each label (focus is an ANSI attribute absent from the stripped pane), so
    toggling cannot move the tuple. Structure is what is compared there.
    """
    """Generalized multi-part submit (DEC-1786866488 §C). ONE batch answers[]:
    [{part, ns:[...], text?}, …]. Replays deterministically: per part apply the
    DELTA digit toggles vs the on-screen `checked` state, Right to the next part,
    then on the Submit tab Enter through the confirm chain; verify menu gone.

    DRY-RUN by default (armed=False): compute + return the plan, press NOTHING.
    Armed is a SEPARATE gate from the single-part MENU_SUBMIT_ARMED — this moved
    multi-part surface must not inherit the single-part arm silently. Toggles are
    the client's intent replayed here at submit; the client does NOT inject
    per-tap digits (punch-list §2). Runs under the per-session lock. Fail-closed:
    menu gone / unreadable -> honest failure, nothing further pressed."""
    import time as _time
    read_fn = read_fn or (lambda: _current_menu(session))
    key_fn = key_fn or (lambda k: _tmux("send-keys", "-t", _st(session), k).returncode == 0)
    type_fn = type_fn or (
        lambda txt: _tmux("send-keys", "-t", _st(session), "-l", txt).returncode == 0)
    pane_fn = pane_fn or (lambda: _session_pane_text(session))
    # Keys that can ANSWER something (Enter, a digit, typed text). Arrows only move; a refusal with none of these
    # left the menu as it was, and only such a refusal may send the card back to the person (durable_first step 5).
    _answering = [0]
    _key_fn, _type_fn = key_fn, type_fn

    def key_fn(k):
        if k == "Enter" or str(k).isdigit():
            _answering[0] += 1
        return _key_fn(k)

    def type_fn(txt):
        _answering[0] += 1
        return _type_fn(txt)
    # SHAPE-GATE FIRST: before the family probe, before the lock, before any read --
    # a malformed ns must cost ZERO keypresses on either menu family.
    answers, _bad_ns = _normalize_ns(answers)
    if _bad_ns is not None:
        return False, {"reason": _bad_ns.get("reason", "bad_ns_shape"), "detail": _bad_ns}
    by_part = {a["part"]: a for a in (answers or []) if isinstance(a, dict)}

    # F6: agy/Gemini menus use a DIFFERENT answer contract (space-toggle /
    # Enter-open-write-in / Enter-submit, no Submit tab). Dispatch to the
    # agy-aware submitter BEFORE taking the per-session lock (menu_submit_agy
    # takes its own — the lock is non-reentrant, so dispatching inside _run's
    # locked region would DEADLOCK). The Claude AUQ replay below can't drive agy.
    _fam_probe = read_fn()
    _skips = sorted(a["part"] for a in (answers or [])
                    if isinstance(a, dict) and a.get("skipped") is True)
    if isinstance(_fam_probe, dict) and _fam_probe.get("menu_family") == "agy":
        # The agy replay has no skip leg (and no Submit tab to carry an unanswered part through):
        # refused here, with zero keys sent, rather than approximated.
        if _skips:
            return False, {"reason": "skip_not_supported", "family": "agy", "parts": _skips}
        return menu_submit_agy(
            session, answers=answers, armed=armed, read_fn=read_fn,
            key_fn=key_fn, type_fn=type_fn, settle_s=settle_s,
            text_present_fn=text_present_fn)
    # Codex menus are answer-in-terminal (gm msg_325ca9bf): a stale pending row for this session
    # would otherwise be replayed below as Claude digits onto the codex screen ('1' on the update
    # prompt is "Update now"). Zero keys have been sent at this point.
    if isinstance(_fam_probe, dict) and _fam_probe.get("menu_family") == "codex":
        return False, {"reason": "answer_in_terminal"}

    # CLAUDE LEG ONLY -- past the agy dispatch above, so the digit-press constraint is
    # applied only where a digit is actually pressed. Zero keys have been sent at this point.
    _unpressable = _digit_pressable_ns(answers)
    if _unpressable is not None:
        return False, {"reason": "option_not_digit_pressable", "detail": _unpressable}

    def _run():
        menu = read_fn()
        if not isinstance(menu, dict):
            return False, {"reason": "menu_gone"}
        # Baseline STRUCTURE for the confirm-time assertion, taken at the part-0 identity
        # read. None when the shape carries no tab bar (agy family, single-part): the
        # comparison then degenerates to None == None and the per-part question gate is
        # what covers that case.
        base_tabs = tuple(menu.get("tabs") or ()) or None
        base_part_count = menu.get("part_count")
        n_parts = menu.get("part_count") or len(by_part) or 1
        plan = []
        for pi in range(min(n_parts, max_parts)):
            ans = by_part.get(pi) or {}
            if ans.get("skipped") is True:
                plan.append({"part": pi, "skipped": True, "toggle": []})
                continue
            want = set(ans.get("ns") or [])
            step = {"part": pi, "toggle": sorted(want)}
            # Per-part free-text (v14 field-test pre-arm fix): carry the own-words
            # `text` into the plan + resolve the free-text option digit so the
            # armed replay selects it and types. Was SILENTLY DROPPED before.
            if ans.get("text"):
                step["text"] = ans["text"]
                step["free_text_n"] = _part_free_text_n(menu)  # None-ok in dry-run
            plan.append(step)
        if not armed:
            # Identity for the part ACTUALLY on screen. A dry-run that returns a plan for a
            # digit that is not an option teaches the client its payload is fine and fails
            # only once armed -- the same trap the shape gate refuses in dry-run. Limited to
            # the on-screen part by construction: a passive read exposes only that part's
            # options, so checking another part here could only guess.
            _cur_pi = menu.get("part_index") or 0
            _cur_ans = by_part.get(_cur_pi) or {}
            _cur_want = set(_cur_ans.get("ns") or [])
            _cur_want.discard(_part_free_text_n(menu))
            _off = _ns_on_part(_cur_want, menu)
            if _off is not None:
                return False, {"reason": "n_not_on_part", "part": _cur_pi, "n": _off,
                               "phase": "dry_run_identity"}
            return True, {"would_submit": True, "dry_run": True, "plan": plan}

        # ARMED replay — IDENTITY-VERIFIED navigation (double-advance fix 2026-08-26).
        # PRE-FLIGHT (zero keypress): the batch must answer EVERY part. An incomplete
        # batch (a part with neither ns nor text) can never verified-submit -> fail-
        # closed BEFORE actuating anything. This is the load-bearing anti-silent-under-
        # answer guard (§1): the old blind-Right loop would submit a skipped part BLANK.
        # A part EXPLICITLY skipped ({part, skipped: true}) is not missing: it is stepped past with
        # nothing pressed, and the CLI's review screen submits it unanswered. Only an absent part
        # (neither answered nor skipped) is the silent under-answer this guard exists for.
        n_all = min(n_parts, max_parts)
        skipped = {pi for pi in range(n_all) if (by_part.get(pi) or {}).get("skipped") is True}
        pre_missing = [pi for pi in range(n_all)
                       if pi not in skipped
                       and not ((by_part.get(pi) or {}).get("ns")
                                or (by_part.get(pi) or {}).get("text"))]
        if pre_missing:
            return False, {"reason": "parts_unanswered", "phase": "pre_submit",
                           "parts": pre_missing}
        if len(skipped) >= n_all:
            return False, {"reason": "nothing_answered", "phase": "pre_submit"}
        expected = {}                                # part -> what the review screen must show

        for pi in range(n_all):
            # Navigate to the EXPECTED part (Right/Left as needed), NOT a blind advance —
            # tolerates a single-select auto-advance instead of double-advancing past it.
            ok, info = _nav_to_part(pi, read_fn=read_fn, key_fn=key_fn, settle_s=settle_s)
            if not ok:
                return False, {**info, "phase": f"nav_part{pi}"}
            menu = read_fn()
            if not isinstance(menu, dict):
                return False, {"reason": "menu_gone", "phase": f"part{pi}"}
            # PER-PART IDENTITY, before anything is pressed for this part. `_nav_to_part`
            # verifies `part_index` ALONE, so the pane can flip between one part's toggles
            # and the next; checking only before the first toggle leaves the rest of the
            # replay unguarded, and overlapping option digits make that a WRONG ANSWER
            # rather than a failed one.
            if expect_questions:
                _want_q = expect_questions.get(pi)
                if _want_q:
                    _a, _b = _q_norm(menu.get("question")), _q_norm(_want_q)
                    if not _a or not (_a in _b or _b in _a):
                        return False, {"reason": "menu_changed", "part": pi,
                                       "phase": f"identity{pi}",
                                       "detail": "the pane is not the menu this answer "
                                                 "was drafted against"}
            ans = by_part.get(pi) or {}
            if pi in skipped:
                # Nothing is pressed for a skipped part. A tick already on screen (someone answered
                # it at the terminal) would be submitted as an answer the person chose to skip, so
                # that refuses rather than unticking what someone else chose.
                if _part_current_checked(menu):
                    return False, {"reason": "skipped_part_answered_on_screen", "part": pi,
                                   "phase": f"skip{pi}"}
                continue
            text = ans.get("text")
            ft_n = _part_free_text_n(menu)           # from the fresh current-part read
            want = set(ans.get("ns") or [])
            want.discard(ft_n)                       # free-text is injected, never toggled
            # IDENTITY (not shape): refuse a digit that is not an option of THIS part,
            # before anything is pressed for it.
            _off = _ns_on_part(want, menu)
            if _off is not None:
                return False, {"reason": "n_not_on_part", "part": pi, "n": _off,
                               "phase": f"identity{pi}"}
            _labels = {o.get("n"): o.get("label") for o in _part_options(menu)}
            expected[pi] = {"question": menu.get("question"), "text": text,
                            "labels": [_labels.get(n) for n in _part_option_ns(menu) if n in want]}
            if text and ft_n is None:
                # Refused before any key for this part: a filled or unrecognised own-words row would
                # otherwise read as an unwanted tick and be toggled off first.
                return False, {"reason": "no_free_text_option", "phase": f"text{pi}"}
            if _part_is_multi(menu):
                # MULTI-SELECT, DETERMINISTIC (gm msg_d0e51e99, the 12-01 lab): (1) every tick FIRST, each
                # read back before the next, while no field is open, so a digit can never be typed into
                # the own-words field; (2) then the own words; (3) then the whole part is checked against
                # the answer before anything moves on. The old order (words, then blind digits) lost both
                # digits on a lab seat and would have submitted what was left.
                have = _part_current_checked(menu)
                have.discard(ft_n)                   # never toggle the free-text row off
                for n in sorted(want ^ have):        # DELTA toggles only
                    ok, info = _toggle_verified(n, n in want, read_fn=read_fn, key_fn=key_fn,
                                                settle_s=settle_s)
                    if not ok:
                        return False, {**info, "part": pi, "phase": f"toggle{pi}"}
                if text:
                    if ft_n is None:
                        return False, {"reason": "no_free_text_option", "phase": f"text{pi}"}
                    ok, info = _inject_part_free_text(
                        ft_n, text, read_fn=read_fn, key_fn=key_fn,
                        type_fn=type_fn, settle_s=settle_s)
                    if not ok:
                        info["phase"] = f"freetext{pi}"
                        return False, info
                menu = read_fn()
                if not isinstance(menu, dict):
                    return False, {"reason": "menu_gone", "phase": f"verify{pi}"}
                got = _part_current_checked(menu) - {ft_n}
                if got != want:
                    return False, {"reason": "answer_not_on_screen", "part": pi, "phase": f"verify{pi}",
                                   "want": sorted(want), "on_screen": sorted(got)}
                if text and not (ft_n in _part_current_checked(menu) and _free_text_value_present(menu, text)):
                    return False, {"reason": "free_text_not_on_screen", "part": pi, "phase": f"verify{pi}"}
            else:
                # SINGLE-SELECT: one answer per part, and it moves on (auto-advance). Own words ARE the answer:
                # typed into the focused row and committed with Enter (_type_single_select_own_words); a pick
                # beside them would replace them, so that is refused before any key for this part.
                if text:
                    if ft_n is None:
                        return False, {"reason": "no_free_text_option", "phase": f"text{pi}"}
                    if want:
                        return False, {"reason": "own_words_and_pick_on_single_select", "part": pi,
                                       "phase": f"text{pi}"}
                    if "\n" in text or "\r" in text:
                        # The field is one line, and a typed line break could commit part of the words and type the
                        # rest onto the next part: the words go in as one line, and the review must show that line.
                        text = " ".join(text.split())
                        expected[pi]["text"] = text
                    ok, info = _type_single_select_own_words(
                        pi, ft_n, text, read_fn=read_fn, key_fn=key_fn, type_fn=type_fn,
                        pane_fn=pane_fn, settle_s=settle_s)
                    if not ok:
                        return False, info
                    continue
                menu = read_fn()
                if not isinstance(menu, dict):
                    return False, {"reason": "menu_gone", "phase": f"togglepart{pi}"}
                have = _part_current_checked(menu)
                have.discard(ft_n)
                for n in sorted(want ^ have):
                    if not key_fn(n):
                        return False, {"reason": "send_failed", "phase": f"toggle{pi}"}
                    if settle_s:
                        _time.sleep(settle_s)
            # NO blind Right here — the next iteration's _nav_to_part positions us,
            # absorbing a single-select auto-advance (the double-advance root cause).

        # ALL-PARTS-ANSWERED is guarded on TWO legs (§1.1b Stage-2, bar-3 ruling):
        #  (i) PRE-FLIGHT (above): the batch must answer every part (zero keypress) +
        #      identity-verified _nav_to_part VISITED + applied every part — the
        #      double-advance can no longer silently skip one.
        #  (ii) CONFIRM-TIME PANE-TRUTH assertion (below): the positive check at the
        #      ONLY race-free point. A per-part pane RE-READ was rejected (it fail-closes
        #      on unreflected just-applied toggles = false-block a valid submit). Instead,
        #      at the confirm/Review screen — one read, where every part rendered its
        #      state long ago so reflection timing is a non-issue — read the tab bar's
        #      per-part ☒/☐ markers. ANY question-tab still ☐ => a keypress silently
        #      didn't land => fail-closed, do NOT Submit. FAIL-OPEN on marker ambiguity
        #      (a tab with no recognizable marker => answered:None => not asserted), so a
        #      capture variant that doesn't render markers degrades to leg (i), never a
        #      false block.
        ok, info = _nav_to_confirm(read_fn=read_fn, key_fn=key_fn, settle_s=settle_s)
        if not ok:
            return False, {**info, "phase": "nav_confirm"}

        _cmenu = read_fn()
        # STRUCTURAL IDENTITY before the Enter. See the docstring for why this cannot be a
        # question comparison. Only asserted when the baseline HAD a tab bar.
        if expect_questions and isinstance(_cmenu, dict) and base_tabs is not None:
            _now_tabs = tuple(_cmenu.get("tabs") or ()) or None
            _now_pc = _cmenu.get("part_count")
            if _now_tabs != base_tabs or _now_pc != base_part_count:
                return False, {"reason": "menu_changed", "phase": "confirm_structure",
                               "detail": "the tab bar or part count changed between the "
                                         "answer's first part and the submit screen"}
        if isinstance(_cmenu, dict):
            _ts = _cmenu.get("tab_state")
            if isinstance(_ts, list) and _ts:
                # explicit ☐ only (answered is False); answered None = ambiguous = fail-open.
                unanswered = [i for i, t in enumerate(_ts)
                              if isinstance(t, dict) and t.get("answered") is False]
                # A skipped part SHOULD read ☐; any other ☐ is a keypress that did not land.
                not_landed = [i for i in unanswered if i not in skipped]
                if not_landed:
                    return False, {"reason": "parts_unanswered", "phase": "confirm",
                                   "parts": not_landed}
                skip_answered = [i for i, t in enumerate(_ts)
                                 if i in skipped and isinstance(t, dict) and t.get("answered") is True]
                if skip_answered:
                    return False, {"reason": "skipped_part_answered_on_screen", "phase": "confirm",
                                   "parts": skip_answered}
            # REVIEW = THE ANSWER (gm msg_d0e51e99): the review screen lists each question with what will
            # be submitted for it. Every answered part must show exactly the ticks and words asked for,
            # or nothing is submitted (a tab's ☒ alone is satisfied by the own-words tick).
            _rv = _review_mismatch(_cmenu, expected)
            if _rv is not None:
                return False, {"reason": "review_mismatch", "phase": "review", **_rv}

        # Submit tab: Enter through the confirm chain, DRIVEN BY on-screen state
        # (verify the menu is gone; the "Ready to submit? -> 1. Submit answers"
        # extra confirm is variant-dependent, so drive by what's on screen, not a
        # fixed count). Retry once, honest failure with the phase it died in.
        # PRECONDITION (congruence DEC-1787565310, AGY leg): only start driving Enter
        # once a submit control is on screen. If the menu is already gone -> submitted;
        # if it's still a live NON-confirm part (e.g. Right failed to advance) ->
        # fail-closed, NEVER blind-Enter into a checkbox part.
        _pre = read_fn()
        if _pre is None:
            return True, {"submitted": True, "attempts": 0}
        if isinstance(_pre, dict) and not _menu_is_confirm(_pre):
            return False, {"reason": "not_on_submit_tab", "phase": "pre_submit"}
        for attempt in range(1, 4):
            menu = read_fn()
            if not isinstance(menu, dict):
                return True, {"submitted": True, "attempts": attempt}
            if not key_fn("Enter"):
                return False, {"reason": "send_failed", "phase": "submit"}
            if settle_s:
                _time.sleep(settle_s)
        if not isinstance(read_fn(), dict):
            return True, {"submitted": True, "attempts": 3}
        return False, {"reason": "unverified_submit", "phase": "submit"}

    with _session_send_lock(session):
        ok, info = _run()
    if not ok and isinstance(info, dict):
        info = {**info, "answer_keys": _answering[0]}
    return ok, info


# --- condition-6: DURABLE-FIRST multi-part SUBMIT (Bug-3 answer-loss fix) ------
# DEC-1787700374. The live incident (2026-08-30): the operator answered a multi-part AUQ,
# the client POSTed the batch into the LIVE PANE (menu_batch_submit), the pane
# menu had already closed, the submit 409'd `menu_gone`, and the ENTIRE batch of
# answers evaporated with NO durable fallback. Plain approvals survive because
# they post to the durable approval_requests ledger; multi-part menus did not.
#
# Fix: persist the answer batch onto the durable ledger row FIRST (validated
# against the condition-1 hydrated parts[]), THEN best-effort pane replay. A
# `menu_gone` AFTER persist = answer RECORDED + surfaced for delivery, returned
# as SUCCESS-WITH-NOTICE, never loss. Durable persist is NOT gated by the arm
# (dry-run + durable-persist ship before MENU_MULTIPART_SUBMIT_ARMED); only the
# live-pane replay is armed.

def _validate_batch_answer(row, answers):
    """Validate a multi-part answer batch against the row's CONDITION-1 HYDRATED
    parts[]. Returns an error string, or None if the batch is answerable + would
    persist a COMPLETE answer. Fail-closed: a batch that cannot be validated
    against a fully-walked parts[] is REFUSED (never a half-write onto a
    part-0-only capture — that is exactly the answer-loss / HTTP-400 class
    condition-1 exists to prevent)."""
    if not isinstance(row, dict) or row.get("kind") != "menu":
        return "not a menu row"
    menu = _menu(row) or {}
    if menu.get("ambiguous_options"):      # see _validate_option_answer
        return "ambiguous_options"
    parts = menu.get("parts")
    if not menu.get("walk_complete") or not isinstance(parts, list) or not parts:
        return "menu_not_hydrated"                      # can't validate a batch yet
    if not isinstance(answers, list) or not answers:
        return "answers[] required"
    by_index = {}
    for p in parts:
        if isinstance(p, dict) and isinstance(p.get("index"), int):
            by_index[p["index"]] = p
    part_count = menu.get("part_count") or len(by_index)
    answered = set()
    skipped = set()
    for a in answers:
        if not isinstance(a, dict):
            return "each answer must be an object"
        pi = a.get("part")
        if not isinstance(pi, int) or pi not in by_index:
            return f"answer references unknown part {pi!r}"
        part = by_index[pi]
        if a.get("skipped") is True:
            if a.get("ns") or a.get("text"):
                return f"part {pi}: a skipped part cannot carry an answer"
            skipped.add(pi)
            continue
        valid_ns = {str(o.get("n")) for o in (part.get("options") or [])
                    if isinstance(o, dict)}
        ns = a.get("ns") or []
        if not isinstance(ns, list):
            return f"part {pi}: ns must be a list"
        for n in ns:
            if str(n) not in valid_ns:
                return f"part {pi}: option {n!r} is not a captured option"
        has_text = bool(a.get("text"))
        if not ns and not has_text:
            return f"part {pi}: no option selected and no own-words text"
        # A single-choice part takes ONE answer: the replay types the words into the write-in row
        # and would then press the option's digit, which replaces them on screen.
        if ns and has_text and part.get("select") != "multi":
            return f"part {pi}: pick an option or type your own words, not both"
        answered.add(pi)
    # COMPLETE-batch guard (mirrors menu_batch_submit's pre-flight): every part is either
    # answered or EXPLICITLY skipped, so the durable record says "skipped" rather than being a
    # silent under-answer. A part simply absent from the batch is a client bug and is refused.
    # The CLI's review screen submits with unanswered parts (it warns, "You have not answered all
    # questions", and still offers Submit answers), so a skip is deliverable as itself.
    missing = [i for i in range(part_count) if i not in answered and i not in skipped]
    if missing:
        return f"parts unanswered: {missing}"
    if not answered:
        return "nothing answered: answer at least one part"
    return None


def _identity_kwargs(submit_fn, expect_questions):
    """{'expect_questions': ...} when `submit_fn` can accept it, else {}.

    Decided by INSPECTING the callable, never by catching TypeError from the call. The
    seam is caller-injectable and an older test seam may predate the kwarg, but
    `try: submit_fn(..., expect_questions=x) except TypeError: submit_fn(...)` is the wrong
    way to tolerate that: a TypeError raised from INSIDE submit_fn -- after it may already
    have pressed keys into the pane -- is indistinguishable at the call site from one raised
    by argument binding. That retry would press a SECOND time and silently drop the identity
    gate this whole change exists to apply, which is the one failure it must not have.
    Inspection happens before the call, so nothing in the body can reach it.

    An unintrospectable callable (C builtin, exotic mock) yields {} -- the pre-identity
    behaviour -- rather than an exception.
    """
    if not expect_questions:
        return {}
    try:
        params = inspect.signature(submit_fn).parameters
    except (TypeError, ValueError):
        return {}
    if ("expect_questions" in params
            or any(q.kind is inspect.Parameter.VAR_KEYWORD for q in params.values())):
        return {"expect_questions": expect_questions}
    return {}


def row_is_durable_with_parts(row):
    """True when an anchor row DOES carry multi-part structure, so absent per-part questions
    are a gap rather than the legacy no-anchor shape that never had them."""
    try:
        menu = _menu(row) or {}
        return bool(menu.get("parts")) or (menu.get("part_count") or 1) > 1
    except Exception:  # noqa: BLE001 — an unreadable row is not worth a crash on a log line
        return False


def _anchor_expect_questions(row):
    """{part_index: question} from the anchor's HYDRATED parts[], for the replay's identity
    gate. A hydrated part's `question` is literally that screen's own parsed question, so a
    live read of part i yields the same string (modulo width rewrap and word-boundary
    truncation, which normalized containment absorbs). Empty dict when the row carries no
    per-part questions -- the caller then passes nothing and the replay behaves as before
    rather than blocking on absent evidence."""
    menu = _menu(row) or {}
    out = {}
    for p in (menu.get("parts") or []):
        if isinstance(p, dict) and isinstance(p.get("index"), int) and p.get("question"):
            out[p["index"]] = _pane_question(p)      # what that screen showed (question_visible on a filled part)
    return out


def _batch_key(answers):
    """Order-insensitive comparable form of a batch: {part: (sorted ns, stripped text)}."""
    out = {}
    for a in answers or []:
        if isinstance(a, dict):
            out[a.get("part")] = (sorted(str(n) for n in (a.get("ns") or [])),
                                  str(a.get("text") or "").strip(), a.get("skipped") is True)
    return out


def _already_or_answered_elsewhere(stored_row, answers):
    """A card-bound retry of a card that already holds a batch. `already` only when the stored
    batch IS this one; otherwise someone else answered the card first, and reporting success
    would show the device its own draft as sent. Returns the stored answers so it can say so."""
    try:
        stored = json.loads((stored_row or {}).get("answer_text") or "null")
    except (TypeError, ValueError):
        stored = None
    if isinstance(stored, list) and _batch_key(stored) == _batch_key(answers):
        return True, {"durable": True, "already": True, "delivered": False,
                      "id": stored_row.get("id")}
    return False, {"reason": "answered_elsewhere", "id": (stored_row or {}).get("id"),
                   "answers": stored if isinstance(stored, list) else None}


def _headless_batch_submit(session, answers, *, store, surface=None, answered_by=None, device=None,
                           expect_row_id=None, deliver_fn=None):
    """durable_first_batch_submit for a headless card, or None when the session's card is not one.
    Same answer-once ledger write (record_batch_answer) and the same validation; the delivery is the
    held request's control response (headless_cards.deliver), once."""
    import headless_cards
    row = store.pending_menu_row_for_session(session)
    if row is None:
        latest = store.latest_menu_row_for_session(session)
        if latest is not None and headless_cards.is_bridged(latest) and latest.get("answer") == "batch":
            if expect_row_id is None or latest.get("id") == expect_row_id:
                return _already_or_answered_elsewhere(latest, answers)
        return None
    if not headless_cards.is_bridged(row):
        return None
    if expect_row_id is not None and row.get("id") != expect_row_id:
        return False, {"reason": "card_mismatch", "card_id": expect_row_id, "anchor_id": row.get("id")}
    err = _validate_batch_answer(row, answers)
    if err:
        return False, {"reason": "batch_validation", "detail": err, "id": row["id"]}
    if not store.record_batch_answer(row["id"], answers, surface=surface, answered_by=answered_by,
                                     device=device):
        return _already_or_answered_elsewhere(store.get(row["id"]) or row, answers)
    row = store.get(row["id"])
    out = (deliver_fn or headless_cards.deliver)(row, store)
    return True, {"durable": True, "delivered": bool(out.get("delivered")), "headless": True,
                  "id": row["id"], **({} if out.get("delivered") else {"delivery": out.get("reason")})}


# A multi-part answer the replay could not put on the agent's screen, with that menu still up: the card's not_sent line.
BATCH_NOT_SENT = ("Not sent: the agent's screen didn't match your answer, so nothing was submitted. "
                  "Tap your answer again.")


def _anchor_menu_up(session, row):
    """The card's OWN menu is on the seat's screen: the question up now is one of the anchor's part questions. Another
    menu (the agent asked something new) or none is not the card's menu."""
    menu = _current_menu(session)
    if not isinstance(menu, dict):
        return False
    a = _q_norm(menu.get("question"))
    return bool(a) and any(b and (a in b or b in a)
                           for b in (_q_norm(q) for q in _anchor_expect_questions(row).values()))


def _log_batch_not_sent(row, reason, sinfo):
    """One answer-telemetry line for a batch that went back to the person (lane menu_batch_replay)."""
    try:
        import approval_resume
        approval_resume._log_delivery(row, "menu_batch_replay", False, reason=f"not_sent:{reason}")
    except Exception as e:  # noqa: BLE001 -- telemetry only
        print(f"[watch_gateway] batch not_sent log failed ({row.get('id')}): {e!r}", file=sys.stderr)
    print(f"[watch_gateway] batch replay not sent ({row.get('id')}): {reason} phase={sinfo.get('phase')}; "
          f"card waits again", file=sys.stderr)


def durable_first_batch_submit(session, answers, *, store, armed=False,
                               submit_fn=None, resume_fn=None,
                               surface=None, answered_by=None, device=None,
                               expect_row_id=None, require_identity_gate=False, menu_open_fn=None):
    """condition-6 orchestrator. Persist the multi-part answer batch to the
    durable approval_requests row FIRST, THEN best-effort live-pane replay.

    Returns (ok, info). ok=False (answer NOT persisted — an honest client-fixable
    refusal, never a silent drop): no_durable_row | batch_validation. ok=True =
    the answer is DURABLE (armed) or a dry-run plan (unarmed); info distinguishes:
      - delivered=True                        pane replay landed it live (armed).
      - delivered=False, delivery=<reason>    armed pane replay could not deliver
                                              (menu_gone/etc) -> SUCCESS-WITH-
                                              NOTICE + a durable delivery fallback
                                              (resume_fn) was fired. NEVER loss.
      - durable=False, dry_run=True           UNARMED: pure dry-run passthrough,
                                              nothing persisted, nothing pressed
                                              (byte-identical to pre-condition-6).

    ARM DISCIPLINE (D3/F11-safe): the durable PERSIST + the fallback digest inject
    engage ONLY on an ARMED submit. Unarmed, the AUQ menu is still on the operator's pane
    (he is looking at it) — persisting-and-clearing it or injecting a digest into
    a pane showing a menu would violate D3/F11 and silently clear an undelivered
    card. So unarmed is a pure dry-run; the arm (MENU_MULTIPART_SUBMIT_ARMED)
    covers the live submit, exactly as today. Seams injectable for hermetic tests.
    """
    # A headless seat's card (scripts/headless_cards.py) has no pane menu behind it: it is answered
    # over the held request, persisted first, armed or not (the arm guards a pane replay, and there is
    # none), and never replayed into a pane.
    hl = _headless_batch_submit(session, answers, store=store, surface=surface,
                                answered_by=answered_by, device=device, expect_row_id=expect_row_id)
    if hl is not None:
        return hl
    submit_fn = submit_fn or menu_batch_submit
    if resume_fn is None:
        import approval_resume
        resume_fn = lambda row, ans: approval_resume.fire_menu_batch_resume(
            row, ans, store=store)

    # UNARMED -> pure dry-run passthrough. No store touch, no clear, no inject:
    # the menu is still live on the operator's pane; the durable-first machinery engages
    # only when a REAL (armed) submit is being attempted.
    if not armed:
        ok, sinfo = submit_fn(session, answers=answers, armed=False)
        if ok:
            # BACK-COMPAT (multipart-menu-client-dev msg_c103f0c9): fielded
            # clients (156/157/160) key dry-run on `ok && !armed && would_submit`.
            # Pass the submit_fn result THROUGH (preserving would_submit + plan)
            # so a dry-run never falls into the plain-ok branch that would clear
            # the draft + resolve the card = phantom answer. Additive fields on top.
            return True, {**sinfo, "durable": False, "delivered": False,
                          "dry_run": True, "id": None}
        return False, {"multipart": True, **sinfo}

    # 1) locate the durable anchor (store-but-mark row, condition-1 hydrated).
    row = store.pending_menu_row_for_session(session)
    # expect_row_id (/menu-submit's card_id): checked on THIS lookup, the one the batch is persisted
    # and identity-gated against, so a newer row written between a caller's own check and here can
    # never receive an answer drafted for the older card.
    if expect_row_id is not None and (row or {}).get("id") != expect_row_id:
        latest = store.latest_menu_row_for_session(session) if row is None else None
        if latest is not None and latest.get("id") == expect_row_id and latest.get("answer") == "batch":
            return _already_or_answered_elsewhere(latest, answers)
        return False, {"reason": "card_mismatch", "card_id": expect_row_id,
                       "anchor_id": (row or {}).get("id")}
    if row is None:
        # No pending anchor: either already answered (idempotent client retry) or
        # never bridged. If the newest menu row for this session is already a
        # persisted batch, treat as already-durable (answer-once) — NOT loss.
        latest = store.latest_menu_row_for_session(session)
        if latest is not None and latest.get("answer") == "batch":
            return True, {"durable": True, "already": True, "delivered": False,
                          "id": latest["id"]}
        # Else honest failure — the client keeps its draft
        # (multipart-menu-client-dev C1-C3), NEVER a pane-only lossy submit.
        return False, {"reason": "no_durable_row", "session": session}

    # A caller that must never replay without the identity gate (a DEVICE: /menu-submit) refuses
    # here, on the SAME lookup the batch is persisted against: a card with parts but no per-part
    # questions would otherwise replay with the gate OFF (logged below, for operator callers).
    if require_identity_gate and row_is_durable_with_parts(row):
        # The replay checks identity per part ONLY where the anchor has that part's question, so
        # one answered part without a question is pressed ungated even when its siblings have one.
        _have_q = _anchor_expect_questions(row)
        _missing = sorted(a.get("part") for a in answers
                          if isinstance(a, dict) and a.get("part") not in _have_q)
        if _missing:
            return False, {"reason": "identity_gate_unavailable", "family": "no_part_questions",
                           "parts": _missing, "id": row.get("id")}

    # 2) validate the batch against the hydrated parts[] BEFORE any write.
    err = _validate_batch_answer(row, answers)
    if err:
        return False, {"reason": "batch_validation", "detail": err, "id": row["id"]}

    # 3) DURABLE-FIRST: persist the batch onto the row (answer-once). THIS is the
    #    no-loss point — everything after is best-effort delivery.
    applied = store.record_batch_answer(row["id"], answers,
                                        surface=surface, answered_by=answered_by,
                                        device=device)
    if not applied:
        # a racing submit already persisted the batch -> already durable, not loss.
        if expect_row_id is not None:
            return _already_or_answered_elsewhere(store.get(row["id"]) or row, answers)
        return True, {"durable": True, "already": True, "delivered": False,
                      "id": row["id"]}
    row = store.get(row["id"])                           # refresh (now 'answered')

    # 4) best-effort live-pane replay (the preferred delivery when the menu is
    #    still up). The answer is ALREADY durable, so any failure below is a
    #    delivery problem, never answer loss.
    # IDENTITY: prove the pane is still the menu this row's answer was drafted against,
    # per part and again at the confirm screen. The anchor is the authority here -- the row
    # is what the operator answered, so a pane that has moved on is a DELIVERY problem, and
    # falling through to step 5 (answer already durable + resume fallback) is the correct
    # destination rather than a refusal.
    _eq = _anchor_expect_questions(row)
    # Decide whether the seam ACCEPTS the kwarg by INSPECTING IT, never by catching a
    # TypeError from the call. A TypeError raised from INSIDE submit_fn -- after it may
    # already have pressed keys -- is indistinguishable at the call site from one raised by
    # argument binding, so an `except TypeError: retry without expect_questions` would press
    # a second time AND silently drop the identity gate this function exists to apply.
    # That is the one failure this gate must not have. Inspection happens before the call,
    # so nothing in the body can reach it.
    _kw = _identity_kwargs(submit_fn, _eq)
    if not _eq and row_is_durable_with_parts(row):
        # A durable anchor that carries parts but no per-part questions would turn the gate
        # OFF silently. Delivery still proceeds (the answer is already durable, and refusing
        # here would be an outage, not a guard), but it must not be INVISIBLE.
        print(f"[watch_gateway] batch replay identity gate OFF for row {row.get('id')}: "
              f"durable anchor carries parts but no per-part questions", file=sys.stderr)
    ok, sinfo = submit_fn(session, answers=answers, armed=True, **_kw)
    if ok and not sinfo.get("dry_run"):
        # delivered live = TERMINAL, the same self-ack approval_resume path (A) does after a
        # keypress (answered -> resumed). Left 'answered', approval_resume picked the row up
        # (option_n is None for a multi-part menu -> path B) and re-delivered the answer as a
        # digest inject AND a queued approval_resolved (one headset answer reached a seat's
        # pane three times).
        try:
            store.ack(row["id"])
        except Exception as e:  # noqa: BLE001 — delivered already; worst case a duplicate later
            print(f"[watch_gateway] durable_first: self-ack failed ({row['id']}): {e}",
                  file=sys.stderr)
        # Resolve any stale mirror dupes for the session (the row we persisted is no
        # longer 'pending', so the resolver skips it).
        try:
            store.resolve_pending_menus_for_session(session)
        except Exception as e:  # noqa: BLE001 — delivery already durable
            print(f"[watch_gateway] durable_first: mirror-resolve failed "
                  f"({session}): {e}", file=sys.stderr)
        return True, {"durable": True, "delivered": True, "id": row["id"],
                      "replay": sinfo}

    # 5) pane replay could NOT deliver (menu_gone / unverified / send_failed).
    #    The answer is already DURABLE — surface it for delivery (durable msg +
    #    best-effort inject into from_agent's live head) and return SUCCESS-WITH-
    #    NOTICE so the client shows "answer landed, the agent will process it".
    delivery = sinfo.get("reason", "not_delivered")
    if delivery != "menu_gone" and sinfo.get("answer_keys") == 0:
        # The replay stopped with the agent's menu still up and nothing submitted (gm msg_855ab22d, Shaw 12-17): the
        # card waits again, in plain words, for a re-tap. Never a digest typed into the seat while its menu is open,
        # never words left in a composer. A menu that has left the screen keeps the durable delivery below.
        try:
            still_up = (menu_open_fn or (lambda: _anchor_menu_up(session, row)))()
        except Exception:  # noqa: BLE001 -- an unread screen keeps the durable delivery
            still_up = False
        if still_up and store.return_to_pending(row["id"], row.get("answered_at"), notice=BATCH_NOT_SENT):
            _log_batch_not_sent(row, delivery, sinfo)
            return True, {"durable": False, "delivered": False, "delivery": delivery, "not_sent": BATCH_NOT_SENT,
                          "notice": BATCH_NOT_SENT, "id": row["id"], "replay": sinfo}
    print(f"[watch_gateway] batch replay not delivered ({row['id']}): {delivery} phase={sinfo.get('phase')}; "
          f"durable delivery", file=sys.stderr)
    try:
        resume_fn(row, answers)
    except Exception as e:  # noqa: BLE001 — the answer is durable even if the
        # fallback delivery hiccups; the watchdog re-fires an 'answered' row.
        print(f"[watch_gateway] durable_first: fallback delivery failed "
              f"({row['id']}): {e}", file=sys.stderr)
    if delivery == "menu_gone":
        notice = ("Answer recorded \u2014 the live menu had already closed, so the "
                  "agent will process your answer from the durable record.")
    else:
        # The replay stopped with the menu still on the agent's screen (a tick that did not land, a review
        # that did not match): say so, instead of claiming it closed (PR #794 r1 S1).
        notice = ("Answer recorded, but it did not land on the agent's screen "
                  f"({delivery}). It is delivered from the durable record once no menu is open "
                  "there; or answer it at the terminal.")
    return True, {"durable": True, "delivered": False, "delivery": delivery,
                  "notice": notice, "id": row["id"], "replay": sinfo}


def menu_submit(session, *, expect_question=None, dry_run=True,
                read_fn=None, key_fn=None, settle_s=0.8):
    """Commit a multi-tab AskUserQuestion by navigating to the Submit tab then
    Enter — NOT an Enter-in-place, which only toggles the highlighted checkbox
    (DEC-1786849794 §3z; learned unblocking the live gm 2026-08-16).

    DRY-RUN (default): navigate Right until the Submit tab is active, VERIFY it,
    then log 'would submit' and RETURN WITHOUT pressing Enter. Armed: Enter +
    verify the menu left the screen, retry once, then honest failure.

    FAIL-CLOSED (COND-2): commits ONLY on an unambiguous has_submit menu whose
    question still matches expect_question (never commit mid-answer on a menu that
    changed under us); any ambiguity — no submit tab, changed question, gone menu,
    submit tab unreachable within the bounded nav — returns a reason and touches
    NOTHING further. Pure over injected seams (read_fn -> parsed menu|None;
    key_fn(k) -> sends one key) so it's hermetically testable; the caller wires
    the real tmux/detector seams.

    LIVE-ARM GATE: dry_run defaults True; the armed path going into production is a
    SEPARATE the operator arm-go — never auto-fired."""
    import time as _time
    read_fn = read_fn or (lambda: _current_menu(session))
    key_fn = key_fn or (lambda k: _tmux("send-keys", "-t", _st(session), k).returncode == 0)

    menu = read_fn()
    if not isinstance(menu, dict):
        return False, {"reason": "menu_gone"}
    if menu.get("menu_family") == "codex":   # answer-in-terminal; not just "no Submit tab" by luck
        return False, {"reason": "answer_in_terminal"}
    if not menu.get("has_submit"):
        return False, {"reason": "no_submit_tab"}
    if expect_question and menu.get("question") != expect_question:
        return False, {"reason": "menu_changed"}

    # Navigate Right to the Submit tab, bounded by the tab count (+1 slack).
    max_nav = len(menu.get("tabs") or []) + 1
    rights = 0
    while not _menu_on_submit_tab(menu) and rights < max_nav:
        if not key_fn("Right"):
            return False, {"reason": "send_failed", "phase": "nav"}
        rights += 1
        if settle_s:
            _time.sleep(settle_s)
        menu = read_fn()
        if not isinstance(menu, dict):
            return False, {"reason": "menu_gone", "phase": "nav"}
    if not _menu_on_submit_tab(menu):
        return False, {"reason": "submit_tab_unreached", "nav_rights": rights}

    if dry_run:
        return True, {"would_submit": True, "dry_run": True, "nav_rights": rights}

    # Armed: press Enter on the Submit tab, verify the menu left the screen.
    for attempt in (1, 2):
        if not key_fn("Enter"):
            return False, {"reason": "send_failed", "phase": "submit"}
        if settle_s:
            _time.sleep(settle_s if attempt == 1 else settle_s * 2)
        if not isinstance(read_fn(), dict):
            return True, {"submitted": True, "nav_rights": rights, "attempts": attempt}
    return False, {"reason": "unverified_submit", "nav_rights": rights}


# ---------------------------------------------------------------------------
# S3.0 — Protected-sessions choke-point (Universal Decision-Surface Pipeline
# spec §3.0-1). A gm-owned registry names sessions automation must NEVER
# actuate (the operator-live surfaces, *-fieldtest, e2e-menu-scratch, gm). The gateway
# is the single auth'd actuation choke-point: an automation-origin caller
# (self-identified via the X-Actor header) targeting a protected session is
# refused server-side (403) on /agent-message, /agent-key, /agent-menu-capture
# — regardless of which script asks. Interactive agents driving their OWN pane,
# and the operator's app/watch answering a surface (no automation actor), are
# unaffected. SHIPS DISABLED (enabled:false) — gm confirms seed names + flips
# enabled after a clean shadow window. Fail-OPEN on a missing/broken registry:
# enforcement only ever ADDS 403s, and only when explicitly enabled.
# ---------------------------------------------------------------------------
PROTECTED_SESSIONS_PATH = ORCH_DIR / "state" / "protected-sessions.json"
_PROTECTED_CACHE = {"mtime": None, "cfg": None}
_PROTECTED_DEFAULT = {"enabled": False, "protected": [], "protected_prefixes": []}


def _protected_cfg():
    """Hot-reloaded protected-sessions registry (mtime-cached)."""
    try:
        mtime = PROTECTED_SESSIONS_PATH.stat().st_mtime
    except OSError:
        _PROTECTED_CACHE["mtime"] = None
        _PROTECTED_CACHE["cfg"] = None
        return dict(_PROTECTED_DEFAULT)
    if _PROTECTED_CACHE["mtime"] != mtime or _PROTECTED_CACHE["cfg"] is None:
        try:
            cfg = json.loads(PROTECTED_SESSIONS_PATH.read_text())
            if not isinstance(cfg, dict):
                cfg = dict(_PROTECTED_DEFAULT)
        except (OSError, ValueError):
            cfg = dict(_PROTECTED_DEFAULT)
        _PROTECTED_CACHE["mtime"] = mtime
        _PROTECTED_CACHE["cfg"] = cfg
    return _PROTECTED_CACHE["cfg"]


def _session_is_protected(session, cfg=None):
    cfg = cfg if cfg is not None else _protected_cfg()
    if session in (cfg.get("protected") or []):
        return True
    for pref in (cfg.get("protected_prefixes") or []):
        if pref and session.startswith(pref):
            return True
    return False


def _parse_actor(request):
    """(class, name) from the X-Actor header. Format '<class>:<name>' or
    '<class>'. class in {automation, interactive, operator, app}. Absent -> (None,
    None). Only the 'automation' class is ever refused."""
    raw = (request.headers.get("X-Actor", "") or "").strip()
    if not raw:
        return None, None
    if ":" in raw:
        cls, name = raw.split(":", 1)
        return cls.strip().lower(), name.strip()
    return raw.lower(), None


def _protected_refusal(request, session):
    """None if allowed; a refusal dict (-> 403) if the protected-sessions
    choke-point blocks this actuation. OFF unless the registry has
    enabled:true. Only automation-origin callers are refused; interactive
    self-drive + the operator's app are unaffected."""
    cfg = _protected_cfg()
    if not cfg.get("enabled"):
        return None
    if not _session_is_protected(session, cfg):
        return None
    actor_class, actor_name = _parse_actor(request)
    if actor_class == "automation":
        return {"ok": False, "error": "protected session",
                "reason": "automation_actuation_refused",
                "session": session, "actor": actor_name or "automation"}
    return None


# S3.0-(b) — deploy-currency guard (spec §3.0-2). /health returns a code-version
# stamp (content-sha + mtime of the serving modules) so every arm-flip/respawn
# can verify the running code is current without proc-start-vs-mtime archaeology.
_SERVING_MODULES = ("watch_gateway.py", "agent-status.py", "menu_bridge.py",
                    "menu_bridge_core.py", "approval_notify.py")


def _code_version_stamp():
    here = Path(__file__).resolve().parent
    modules = {}
    combined = hashlib.sha256()
    for name in _SERVING_MODULES:
        p = here / name
        try:
            data = p.read_bytes()
            sha = hashlib.sha256(data).hexdigest()[:12]
            mtime = round(p.stat().st_mtime, 3)
        except OSError:
            sha, mtime = None, None
        modules[name] = {"sha": sha, "mtime": mtime}
        if sha:
            combined.update(sha.encode())
    return {"stamp": combined.hexdigest()[:12], "modules": modules}


# ---------------------------------------------------------------------------
# §9.6 P0 accept-and-hold (queue-slice) — the operator's live queueing regression fix.
# DEC-1786881813 CONSENSUS; gm-blessed. Today /agent-message 409s when the
# target is mid-turn, so the operator's message reads as "not sent". Instead: for a
# capability-signaling client (body accepts:["held"]), the PURE mid-turn
# 'working' refusal becomes a DURABLE-FIRST accept — persist the message as a
# msg_store row (row = truth) and return 200 held_for_boundary; the boundary/
# router path delivers it once, verified, at the target's turn end.
# BINDING CONTRACT (initiative-pm-architect-v2 + v14 msg_82b5ed49):
#   1. held != delivered — distinct {held:true, state:"held_for_boundary"} so the
#      client renders the amber 'queued' bubble, not a sent tick.
#   2. STRANDED/unsubmitted-composer 409 is PRESERVED with its composer-holds
#      payload — ONLY the pure working refusal (state=="working", no stranded
#      dict, no composer_text) converts; the composer-holds class never does.
#   3. MIXED-CLIENT GUARD — held returned ONLY when "held" ∈ accepts; a
#      non-signaling (pre-97) client keeps the full legacy 409 contract, so it
#      never reads a held 200 as 'not sent' -> no duplicate-delivery.
# ---------------------------------------------------------------------------
def _held_store():
    from msg_store import MessageStore
    return MessageStore()


def g3_accept_notify(row, *, enabled, hold_fn=None, log_fn=None):
    """G3 accept-notify (DEC-1787032722 Piece 4; universal-pipeline G3
    correction): EVERY accepted completion notifies from_agent — the 6ms
    silent-auto-ack killed rider intent (the operator's accept was a go-signal;
    resume_attempts:0, nothing delivered). One line, via the PROVEN held-row
    boundary lane (hold-if-working, bundle, once-only, stamp) — no parallel
    delivery mechanism, and structurally zero Telegram (gm's notify-only bind).

    enabled False (G3_ACCEPT_NOTIFY_ENABLED unset/!=1, the default) = SHADOW:
    log would-notify, write nothing. Returns the held row id or None."""
    _log = log_fn or (lambda m: print(m, file=sys.stderr))
    body = (f"[completion ACCEPTED {row['id']}] the operator accepted your completion: "
            f"'{row.get('question', '')}' — loop closed.")
    if row.get("answer_text"):
        # the exact silent-death class: intent riding the accept must surface
        body += f" Rider note from the operator: {row['answer_text']}"
    body = body.replace("\n", " ")          # ONE line — rides bundling cleanly
    if not enabled:
        _log(f"[G3] would-notify from_agent={row.get('from_agent')} "
             f"row={row.get('id')} (shadow, G3_ACCEPT_NOTIFY_ENABLED off)")
        return None
    return (hold_fn or _hold_for_boundary)(row["from_agent"], body,
                                           "operator", origin="g3-accept-notify")


def _hold_for_boundary(session, text, actor, origin="app", hold_class=None, hold_why=None):
    """Durable-first: persist a held mid-turn send as a msg_store row (row =
    truth) for raw + verified delivery at the target's turn boundary. Returns the
    row id.

    ATTRIBUTION (owner_pm ruling msg_b972282f): from_agent = the human PRINCIPAL
    'operator' (matching tenant_id), NOT 'operator-direct' (a registry session identity
    that would tangle resolve/lineage). the operator's chat is principal traffic, exempt
    from triage — a plain row + correct from_agent is the whole requirement; the
    boundary-inject attribution line reads as from the operator. A genuine agent driving
    via X-Actor still attributes to itself. The origin SURFACE (app/dashboard)
    rides metadata.source. deliver_raw -> RAW verified-inject (a direct chat
    message, not the router's [MSG] envelope); held_for_boundary tags it for the
    boundary-delivery path + the guard-(a) held-SLA escalation."""
    if _slash_lines(text) or _ends_session(text):
        # A held row is typed RAW at a turn boundary with nobody watching: "/exit" would end the session,
        # "/clear" wipe its context. Never stored; this is the only gate between the row and the keys.
        raise ValueError("a slash command is never held for later delivery")
    store = _held_store()
    return store.send(
        from_agent=actor or "operator",
        to_agent=session,
        type="held_message",
        body=text,
        priority="high",
        source="gateway_hold",
        metadata={"held_for_boundary": True, "deliver_raw": True,
                  "source": origin or "app", "accepts": ["held"],
                  **({"hold_class": hold_class} if hold_class else {}),
                  **({"hold_why": str(hold_why)[:200]} if hold_why else {})},
    )


def _waiting_for(session):
    """deliver_now.waiting_summary for a session: its pending mail (addressed to the session or
    to the agent registered on it) and the router's latest hold reason."""
    from scripts import deliver_now
    reg = _load_json(ORCH_DIR / "registry.json") or {}
    name, _meta = _resolve_sess_meta(reg.get("agents", {}) if isinstance(reg, dict) else {}) \
        .get(session, (session, {}))
    store = _held_store()
    with store._conn() as conn:
        rows = [dict(r) for r in conn.execute(
            "SELECT id, from_agent, subject, created_at FROM messages WHERE status='pending' "
            "AND to_agent IN (?, ?) ORDER BY created_at ASC LIMIT 50", [session, name]).fetchall()]
    holds = _load_json(ORCH_DIR / "state" / "message-router-holds.json") or {}
    return deliver_now.waiting_summary(rows, holds if isinstance(holds, dict) else {}, session)


def _pending_for_session(session, message_id):
    """True when `message_id` is mail still pending for this session (addressed to the session or to the agent
    registered on it), the only row a chip's Deliver now may waive."""
    reg = _load_json(ORCH_DIR / "registry.json") or {}
    name, _meta = _resolve_sess_meta(reg.get("agents", {}) if isinstance(reg, dict) else {}) \
        .get(session, (session, {}))
    with _held_store()._conn() as conn:
        row = conn.execute("SELECT to_agent FROM messages WHERE id=? AND status='pending'", [message_id]).fetchone()
    if row is None:
        return False
    # Any of the seat's names: a row parked under an earlier generation's name is forwarded to this session by the
    # router (Claude gate + grok on #848), so its chip must not 404.
    import away as AW
    to = str(row[0] or "")
    return to in (session, name) or AW.seat_root(to) in (AW.seat_root(session), AW.seat_root(name))


_DELIVER_NOW_ID_RE = re.compile(r"^msg_[A-Za-z0-9_]{1,76}$")


def _waiver_view(deliver_now, waiver):
    """A waiver as /held and /deliver-now show it: `waiver` is the session-wide press only (the banner reads any
    waiver as "delivering all" and hides its button); chip presses are listed by id in `waiver_messages`."""
    if waiver is not None and not deliver_now.session_wide(waiver):
        return {"waiver": None, "waiver_messages": list(waiver.get("message_ids") or [])}
    return {"waiver": waiver}


async def handle_agent_thread(request):
    """GET /agent-thread?a=<seat>&b=<seat> (or ?agents=a,b,c) [&before=<created_at>][&limit=N] -> {ok, agents,
    messages, next_before, has_more}: the mail among those agents, newest first, read-only (scripts/agent_thread.py)."""
    if not _authorized(request):
        return _json({"ok": False, "error": "unauthorized"}, status=401)
    import agent_thread
    q = request.query
    try:
        agents = agent_thread.parse_agents(q.get("a"), q.get("b"), q.get("agents"))
    except ValueError as e:
        return _json({"ok": False, "error": str(e)}, status=400)
    try:
        limit = int(q.get("limit") or agent_thread.DEFAULT_LIMIT)
    except ValueError:
        return _json({"ok": False, "error": "limit must be a number"}, status=400)
    import asyncio
    try:
        out = await asyncio.get_event_loop().run_in_executor(
            None, lambda: agent_thread.thread(ORCH_DIR, agents, before=q.get("before") or None, limit=limit))
    except ValueError as e:
        return _json({"ok": False, "error": str(e)}, status=400)
    return _json({"ok": True, **out})


async def handle_agent_thread_pairs(request):
    """GET /agent-thread/pairs[?hours=72] -> {ok, pairs:[{a, b, count, last_at}], hours}: the pair picker."""
    if not _authorized(request):
        return _json({"ok": False, "error": "unauthorized"}, status=401)
    import agent_thread
    try:
        hours = int(request.query.get("hours") or agent_thread.DEFAULT_PAIR_HOURS)
    except ValueError:
        return _json({"ok": False, "error": "hours must be a number"}, status=400)
    import asyncio
    out = await asyncio.get_event_loop().run_in_executor(None, lambda: agent_thread.pairs(ORCH_DIR, hours=hours))
    return _json({"ok": True, **out})


async def handle_held(request):
    """GET /held?session=<s> -> {ok, count, messages, reason, waiver, waiver_messages?} (_waiver_view)."""
    if not _authorized(request):
        return _json({"ok": False, "error": "unauthorized"}, status=401)
    session = str(request.query.get("session", "")).strip()
    if not session:
        return _json({"ok": False, "error": "session required"}, status=400)
    refusal = _protected_refusal(request, session)
    if refusal is not None:
        return _json(refusal, status=403)
    from scripts import deliver_now
    import asyncio
    try:
        out = await asyncio.get_event_loop().run_in_executor(None, _waiting_for, session)
        waiver = deliver_now.active_waiver(ORCH_DIR, session)
    except ValueError:
        return _json({"ok": False, "error": "bad session"}, status=400)
    return _json({"ok": True, **out, **_waiver_view(deliver_now, waiver)})


def _kick_router():
    """One router pass now instead of at the next cron minute. Its own lock makes this a no-op
    while a pass is already running; the waiver lasts 5 minutes either way."""
    import subprocess
    router = os.path.join(os.path.dirname(os.path.abspath(__file__)), "message-router.py")
    # Beside the router beat's own log (`orchestra up` writes <data dir>/logs/router.log): what this pass says
    # belongs where the router is read, not nowhere.
    logf = Path(ORCH_DIR) / "logs" / "router.log"
    try:
        with (open(logf, "ab") if logf.parent.is_dir() else open(os.devnull, "wb")) as sink:
            subprocess.Popen([sys.executable, router], stdin=subprocess.DEVNULL,
                             stdout=sink, stderr=sink,
                             start_new_session=True, env={**os.environ, "ORCHESTRA_DIR": str(ORCH_DIR)})
        return True
    except OSError:
        return False


KICK_DEBOUNCE_S = 30
_last_kick = {"at": -1e18}


def _kick_router_debounced():
    """At most one router start per KICK_DEBOUNCE_S, however often the button is pressed; the
    waiver itself is written on every press and the cron pass picks it up regardless."""
    import time as _time
    now = _time.monotonic()
    if now - _last_kick["at"] < KICK_DEBOUNCE_S:
        return False
    _last_kick["at"] = now
    return _kick_router()


async def handle_deliver_now(request):
    """POST /deliver-now {session, message_id?} -> waive the soft delivery gates for that session (or, with a
    message_id, for that one pending message) for five minutes (scripts/deliver_now.py) and run a router pass. Hard gates still hold; the reply
    says what is still waiting and why."""
    if not _authorized(request):
        return _json({"ok": False, "error": "unauthorized"}, status=401)
    try:
        data = await request.json()
    except Exception:
        return _json({"ok": False, "error": "bad json"}, status=400)
    session = str((data or {}).get("session", "")).strip()
    if not session:
        return _json({"ok": False, "error": "session required"}, status=400)
    refusal = _protected_refusal(request, session)
    if refusal is not None:
        return _json(refusal, status=403)
    if session not in _tmux_session_names():
        return _json({"ok": False, "error": "no such session"}, status=404)
    from scripts import deliver_now
    _cls, _name = _parse_actor(request)
    _, principal = _resolved_principal(request)
    # A person presses this: a paired device's own token, or a caller that says it is a person's
    # surface (the dashboard's API sends X-Actor: operator:web). The bare fleet token with no
    # actor, or an automation actor, is refused: agents send mail, they do not waive its waits.
    is_device = bool(principal) and principal.get("id") not in (None, "legacy")
    if _cls == "automation" or not (is_device or _cls in ("operator", "interactive", "app")):
        return _json({"ok": False, "error": "deliver-now is pressed by a person: send X-Actor "
                      "operator|interactive|app, or use a paired device"}, status=403)
    by = (principal or {}).get("label") if is_device else None
    by = by or (f"{_cls}:{_name}" if _name else _cls) or "unknown"
    # gm msg_23eb0458: a chip's press names its message; the waiver then covers that pending row only, so a press
    # never delivers another held message the person did not choose. No id = the session-wide press.
    message_id = (data or {}).get("message_id")
    if message_id is not None:
        if not isinstance(message_id, str) or not _DELIVER_NOW_ID_RE.fullmatch(message_id):
            return _json({"ok": False, "error": "message_id must be a msg_ id"}, status=400)
        import asyncio
        if not await asyncio.get_event_loop().run_in_executor(None, _pending_for_session, session, message_id):
            return _json({"ok": False, "error": "message not pending"}, status=404)
    try:
        waiver = deliver_now.write_waiver(ORCH_DIR, session, by, message_id=message_id)
    except ValueError:
        return _json({"ok": False, "error": "bad session"}, status=400)
    import asyncio
    kicked = _kick_router_debounced()
    out = await asyncio.get_event_loop().run_in_executor(None, _waiting_for, session)
    return _json({"ok": True, **_waiver_view(deliver_now, waiver), "router_started": kicked, **out})


def _caller_desc(request) -> str:
    """principal / X-Actor / User-Agent of a request, for a refusal log line (never the bearer itself)."""
    try:
        _, principal = _resolved_principal(request)
        pid = (principal or {}).get("id")
        who = "fleet-bearer" if pid == "legacy" else (f"device:{(principal or {}).get('label') or pid}" if pid else "none")
        actor = (request.headers.get("X-Actor", "") or "-").strip()[:60]
        ua = (request.headers.get("User-Agent", "") or "-").strip()[:80]
        return f"principal={who} actor={actor} ua={ua!r}"
    except Exception:  # noqa: BLE001 — a log line never fails a request
        return "principal=? actor=? ua=?"


#: The plain words a person's app shows for a cause that does NOT clear on its own (the live 409/502 keeps its
#: payload; `activity` is the line the iPhone, watch and web already render). Keyed by the refusal's shape.
PERSON_PERMANENT_WORDS = {
    "composer_text": "Text is sitting unsent in the agent's box. Send or clear it there, then send again.",
    "stranded": "Text is stuck unsent in the agent's box. Send or clear it there, then send again.",
    "stopped": "The agent isn't running. Start it, then send again.",
    "offline": "The agent's background process isn't answering. It may have arrived — check before sending again.",
    "unverified-composer": "This agent's input box can't be typed into safely from here. Use its terminal, or send it mail.",
}


def _person_refusal_words(info):
    """The PERSON_PERMANENT_WORDS line for a refusal that is not held, or None (the detector's words stand)."""
    if info.get("reason") == "unverified-composer":
        return PERSON_PERMANENT_WORDS["unverified-composer"]
    if info.get("escape_sent"):
        return None                          # the interrupt's own words say what happened after the Escape
    if info.get("composer_text"):
        return PERSON_PERMANENT_WORDS["composer_text"]
    if info.get("stranded") or info.get("state") in ("stranded", "queued_input"):
        return PERSON_PERMANENT_WORDS["stranded"]
    if info.get("state") in ("stopped", "crashed"):
        return PERSON_PERMANENT_WORDS["stopped"]
    if info.get("headless") and info.get("state") == "offline":
        return PERSON_PERMANENT_WORDS["offline"]
    return None


def _person_hold_class(info):
    """Why a refused person's send may be HELD, or None when it must get the live answer (409/502) instead.
    ENUMERATE THE SAFE CASES AND DENY THE REST: a hold is only for a cause that ENDS ON ITS OWN or by the operator's
    own answer, after which the router can type the row (pane idle, composer empty). Anything that never clears by
    itself would strand the row (no SLA alert exists), so it keeps the live 409 with its stuck-text payload."""
    reason = info.get("reason")
    if reason == "initializing":
        return "cli_starting"                    # uptime < 10 s: gone in seconds
    if reason != "busy":
        return None                              # unverified-composer (grok), send_failed, journal...: live answer
    if info.get("composer_text") or info.get("stranded"):
        return None                              # text or a chip in the box: only a person clears it -> 409 + text
    recheck = info.get("recheck")
    if recheck:
        return "permission_or_menu" if recheck in ("permission_pending", "no_composer") else None
    state = info.get("state")
    if info.get("headless"):
        if state == "waiting":
            return "question_pending"            # the seat's own question/permission: the operator answers, the turn goes on
        if state == "headless":
            return "idle_only_headless"          # an idle-only caller on a headless seat: the router hands it over
        return None                              # offline: SupervisorDown may come AFTER the write (M2) -> live
    if state == "busy":
        return "pane_lock"                       # another typer's burst (router, nudge): seconds
    if state in ("working", "stalled"):
        return "mid_turn"                        # a running turn (any runtime): ends on its own
    if state == "waiting":
        return "permission_or_menu"              # a menu/permission prompt: cleared by the operator's answer
    return None                                  # stopped, crashed, stranded, queued_input, idle-but-no-composer


#: Every hold class, and why it clears without anyone fixing the pane (the decision table in REPORT.v4.txt).
PERSON_HOLD_CLASSES = ("cli_starting", "pane_lock", "mid_turn", "permission_or_menu", "question_pending",
                       "idle_only_headless")
#: 200, the status every held answer already uses: the shipped iPhone/watch client accepts only
#: 200/409/502 and the Mac grid only 200/409, so a 202 would read there as a failed send.
PERSON_HOLD_STATUS = 200
#: What a held send from a caller with no person signal is told (its idle_only refusal words are about slash commands).
IDLE_ONLY_HOLD_WORDS = "Held: typed when the agent is next idle (this caller is not a person's own app)"


def _person_instant(source, actor_class, held_supported) -> bool:
    """The never-409 path is for a send from a client that reads a held answer:
      - source is not "mail" (lineage/boundary delivery, nudges, boot injects and Arturo's relay say mail), and
      - the caller is not an automation actor (X-Actor automation:*: gateway_deliver's default), and
      - the body has accepts:["held"] (iPhone, watch, Mac, Quest, the web chat, the dashboard, the voice call).
    A client that does not send accepts:["held"] (the reaction wake, the iOS share sheet) keeps the 409,
    because it reads any other answer as a failure (the mixed-client guard). Whether the words may also be
    typed into a RUNNING turn is the separate question _person_surface answers."""
    return source != "mail" and actor_class != "automation" and bool(held_supported)


#: User-Agent prefixes of the shipped Apple apps (gm msg_b73cc273). EVIDENCE: the gateway's access log
#: (~/.orchestra/logs/gateway.log, Nov 15-20) records every POST /agent-message User-Agent as one of
#: "OrchestraUltra/<build> CFNetwork/..." (the iPhone: all 6 refused sends), "OrchestraUltraWatch/<build> ...",
#: "node" (the API, which sends X-Actor operator:web) or "Python-urllib/3.12" (gateway_deliver, which sends
#: X-Actor). The same prefix already names the phone for the menu-instance check (_answer_install_ident).
PERSON_APP_USER_AGENTS = ("OrchestraUltra/", "OrchestraUltraWatch/")


def _person_surface(request) -> bool:
    """A person's own surface, by a signal the shipped clients already send (no app change), in order:
      1. a paired device token (Mac, Quest, iPad): _is_person_surface;
      2. X-Actor operator|interactive|app (web chat and dashboard operator:web, voice operator:voice-call,
         Mac app:mac): _is_person_surface;
      3. the iPhone / watch app User-Agent (PERSON_APP_USER_AGENTS), the phone's fleet bearer having no actor;
      4. an X-Client-Install id (the Mac's per-install header; no agent sends it).
    None of these is a credential: X-Actor, User-Agent and X-Client-Install are the caller's own word, the
    same trust the gateway already gives operator:web. Per-device tokens for the phone close that.
    Anything else (the fleet bearer with no actor and no app signal) is treated as automation: its send is
    held rather than refused, and never typed into a running turn (gm msg_b73cc273)."""
    try:
        if _is_person_surface(request):
            return True
        ua = (request.headers.get("User-Agent", "") or "").strip()
        if ua.startswith(PERSON_APP_USER_AGENTS):
            return True
        return bool((request.headers.get("X-Client-Install", "") or "").strip())
    except Exception:  # noqa: BLE001 — an unreadable request is not a person
        return False


#: A person's hold asks the router for a pass this long after it is written: a short wait lets the reason it
#: was held (another typer's lock, a CLI starting up) clear first. One pass per window however many holds.
PERSON_HOLD_KICK_DELAY_S = 2.5
_person_kick = {"handle": None, "loop": None}


def _person_router_kick():
    """One router pass for the installed bus: msg_store.kick_router_after_send (detached; its own guards:
    installed bus only, never under pytest or MSG_STORE_NO_KICK, flock-serialised)."""
    from msg_store import kick_router_after_send
    kick_router_after_send(_held_store().db_path)


def _run_person_kick():
    try:
        _person_router_kick()
        log.info("AGENT-MESSAGE person hold: router pass requested")
    except Exception as e:  # noqa: BLE001 — a kick never fails anything; the router beat still runs
        log.warning(f"AGENT-MESSAGE person hold: router kick failed: {e!r}")


def _schedule_person_kick(loop):
    """Debounced, never blocking: the first hold in a window schedules one kick PERSON_HOLD_KICK_DELAY_S
    later; holds while it is pending add nothing (so a steady stream still gets a pass every window)."""
    try:
        h = _person_kick.get("handle")
        if (h is not None and not h.cancelled() and _person_kick.get("loop") is loop
                and not loop.is_closed() and h.when() > loop.time()):
            return False

        def _fire():
            # Cleared HERE, on the loop, before the executor runs, and only if the slot still holds THIS handle: a
            # hold that already scheduled the next window's handle keeps it.
            if _person_kick.get("handle") is mine:
                _person_kick["handle"] = None
            loop.run_in_executor(None, _run_person_kick)
        _person_kick["loop"] = loop
        mine = _person_kick["handle"] = loop.call_later(PERSON_HOLD_KICK_DELAY_S, _fire)
        return True
    except Exception as e:  # noqa: BLE001
        # Whatever sat in the slot is not a usable handle: drop it so the next hold schedules a fresh one.
        _person_kick["handle"] = None
        log.warning(f"AGENT-MESSAGE person hold: kick not scheduled: {e!r}")
        return False


# Delivery model: see docs/DELIVERY.md
SERVICE_SEAT_REFUSAL = "This is a service, not an agent: it can't read messages."


_WORDLESS_WARNED: list = []   # the probe-table import failure is logged once, not per registry change


def is_wordless_service(seat, meta) -> bool:
    """A proxy or daemon registered as a seat: runtime "service" AND a DECLARED port or pane probe
    (identity_store/status_reconcile.py SERVICE_PROBES: its liveness is a listener or a pane process) AND no contact
    inbox. Positive evidence only: a service seat with no probe may be a mail reader woken by its own doorbell
    (the external Grok assistants, friday's inbox claim), so it is never refused here."""
    if not isinstance(meta, dict) or meta.get("runtime") != "service":
        return False
    contact = meta.get("contact")
    if isinstance(contact, dict) and contact.get("inbox"):
        return False
    try:
        from scripts.identity_store.status_reconcile import SERVICE_PROBES
    except Exception as e:  # noqa: BLE001 — no table, no positive evidence: never refuse
        if not _WORDLESS_WARNED:
            _WORDLESS_WARNED.append(type(e).__name__)
            log.warning(f"service-seat refusal off: SERVICE_PROBES import failed ({type(e).__name__})")
        return False
    return seat in SERVICE_PROBES


_SERVICE_SEATS_CACHE: dict = {"key": None, "map": {}}


def _service_seat_for(session):
    """The wordless service seat (is_wordless_service) whose id or tmux session is `session`; None for every other
    seat, and on any error (the send path then runs as before). The id/session map is rebuilt only when
    registry.json changes (inode, mtime, size), not parsed on every send. Blind spot, accepted: an in-place rewrite
    to the SAME size within one mtime tick (the projector replaces the file, which changes the inode)."""
    try:
        path = ORCH_DIR / "registry.json"
        st = path.stat()
        key = (str(path), st.st_ino, st.st_mtime_ns, st.st_size)
        if _SERVICE_SEATS_CACHE["key"] != key:
            reg = _load_json(path) or {}
            agents = reg.get("agents", {}) if isinstance(reg, dict) else {}
            m = {}
            for sid, meta in (agents.items() if isinstance(agents, dict) else ()):
                if is_wordless_service(sid, meta):
                    m[sid] = sid
                    if meta.get("tmux_session"):
                        m[str(meta["tmux_session"])] = sid
            _SERVICE_SEATS_CACHE.update(key=key, map=m)
        return _SERVICE_SEATS_CACHE["map"].get(session)
    except Exception:  # noqa: BLE001
        return None


async def handle_agent_message(request):
    """POST /agent-message {session, text, accepts?:["held"]} -> verified inject,
    or (mid-turn working + accepts:["held"]) a durable-first accept-and-hold."""
    if not _authorized(request):
        return _json({"ok": False, "error": "unauthorized"}, status=401)
    try:
        data = await request.json()
    except Exception:
        return _json({"ok": False, "error": "bad json"}, status=400)
    session = str(data.get("session", "")).strip()
    text = str(data.get("text", "")).strip()
    force = bool(data.get("force"))
    # A person's "clear it and send mine": only with force (the composer-hold override it refines). `draft` is the box's
    # text the person saw; when given, a box holding anything else is not touched.
    clear_draft = data.get("clear_draft") is True
    draft = data.get("draft") if isinstance(data.get("draft"), str) else None
    if clear_draft and not force:
        return _json({"ok": False, "error": "clear_draft needs force"}, status=400)
    if clear_draft and draft is None:
        # The box is cleared only of the text the person saw: without it there is nothing to compare against.
        return _json({"ok": False, "error": "clear_draft needs draft (the input box text you saw)"}, status=400)
    # Who is sending: a person's surface (the dashboard, the phone, the watch) unless the caller says it is mail
    # (the lineage daemon's deliveries do). Only a person's /compact starts a switch.
    source = "mail" if data.get("source") == "mail" else "person"
    if not session or not text:
        return _json({"ok": False, "error": "session and text required"}, status=400)
    refusal = _protected_refusal(request, session)
    if refusal is not None:
        return _json(refusal, status=403)
    svc = _service_seat_for(session)
    if svc:
        # A proxy or daemon registered as a seat: nothing in its pane reads words, so a send is refused, never typed
        # or parked in a mailbox nobody reads (gm msg_99e0f9fd). One answer for the web, the phone and the watch.
        log.info(f"AGENT-MESSAGE -> {session}: refused, runtime service ({svc}) {_caller_desc(request)}")
        # 409 with no busy flag, the status of compact_refused on this route: no client offers a hold or an overwrite.
        # The line rides as error, detail (compact_refused's reader) and activity (the hold readers).
        return _json({"ok": False, "delivered": False, "reason": "service_seat", "error": SERVICE_SEAT_REFUSAL,
                      "detail": SERVICE_SEAT_REFUSAL, "activity": SERVICE_SEAT_REFUSAL}, status=409)
    # A headless seat is known by its switch, not by tmux: its words go to the supervisor's socket, so the tmux
    # session list (a subprocess, ~5 ms) is only asked for a pane seat.
    if not _headless_seat_for(session) and session not in _tmux_session_names():
        return _json({"ok": False, "error": "no such session"}, status=404)

    # A slash command is never held (it would be typed raw later, unattended), and "/exit" / "/quit" are refused
    # before anything else: verified_inject's pane-lock refusal comes BEFORE its own slash check, so a busy lock
    # used to turn "/exit" into a held row that the router later typed (review H1).
    # Normalised first (pass 5): a BOM, zero-width or bidi prefix, a fullwidth slash, or a slash command on a later
    # line ("hello\n/exit") is still a slash command for these checks.
    is_slash = bool(_slash_lines(text))
    # Mail keeps the first-line rule it always had (a later line of a long body is pasted, never run); a person's
    # send is checked on every line, because a hold types the row raw later.
    ends = _ends_session(text) if source == "person" else bool(_SLASH_CMD_RE.match(_normalised_lines(text)[0]))
    if ends:
        log.warning(f"AGENT-MESSAGE -> {session}: slash command refused ({(_slash_lines(text) or _normalised_lines(text))[0][:20]!r}) "
                    f"{_caller_desc(request)}")
        return _json({"ok": False, "delivered": False, "reason": "slash_command_refused",
                      "detail": "session-ending command (/exit, /quit) refused on the message path"}, status=502)

    accepts = data.get("accepts")
    held_supported = isinstance(accepts, list) and "held" in accepts
    # INSTANT FOR A PERSON (operator ruling via gm msg_5d3c5a01: "my messages should not be queued, they
    # should be instant"). See _person_instant: a person's surface that reads a held answer.
    _cls, _name = _parse_actor(request)
    instant = _person_instant(source, _cls, held_supported)
    # gm msg_b73cc273: the fleet bearer with no person signal is automation. Its send is still never refused (it
    # is held), but it is typed only into an IDLE pane, never into a running turn.
    idle_only = instant and not _person_surface(request)
    # A person's "now" (body interrupt:true, or ?interrupt=1): Escape first when the seat is mid-turn and the last
    # look is safe, then the words. Only a person's own surface may ask for it; mail and automation never
    # interrupt a turn. The default stays the queued steer (no Escape).
    _q = getattr(request, "query", None) or {}
    interrupt_asked = data.get("interrupt") is True or str(_q.get("interrupt", "")).strip() == "1"
    interrupt = instant and not idle_only and interrupt_asked
    if clear_draft and (not instant or idle_only):
        # Only a person's own surface may empty an agent's input box.
        log.info(f"AGENT-MESSAGE -> {session}: clear_draft refused (not a person's instant send) {_caller_desc(request)}")
        return _json({"ok": False, "delivered": False, "busy": True, "reason": "clear_unverified", "can_clear": False,
                      "activity": "Only a person's own app can clear an agent's input box; nothing was typed."},
                     status=409)
    if interrupt_asked and not interrupt:
        # Interrupting a turn is a stronger act than steering it: who asked and was refused is on record.
        log.info(f"AGENT-MESSAGE -> {session}: interrupt refused (not a person's instant send) {_caller_desc(request)}")

    import asyncio
    if idle_only:
        ok, info = await asyncio.get_event_loop().run_in_executor(
            None, lambda: verified_inject(session, text, force, idle_only=True, source=source))
    else:
        # The call keeps its exact shape unless an interrupt was asked for (mail and automation never see the keyword).
        _kw = {"interrupt": True} if interrupt else {}
        if clear_draft:
            _kw.update(clear_draft=True, draft=draft)
        ok, info = await asyncio.get_event_loop().run_in_executor(
            None, lambda: verified_inject(session, text, force, source=source, **_kw))
    if not ok and info.get("reason") == "clear_unverified":
        # Nothing typed: the box could not be emptied (or changed since the person looked). Never held: the same
        # composer-hold answer, with what the box still holds, so the person decides again.
        log.info(f"AGENT-MESSAGE person -> {session}: clear_draft not done, nothing typed "
                 f"({info.get('activity')}) {_caller_desc(request)}")
        return _json({"ok": False, "delivered": False, "busy": True, **info}, status=409)
    if instant and ok and info.get("cleared_draft") is not None:
        log.info(f"AGENT-MESSAGE person -> {session}: cleared the box ({len(info['cleared_draft'])} chars) and sent "
                 f"{_caller_desc(request)}")
    if not ok and info.get("reason") == "compact_refused":
        # A plain refusal the person reads as is ("Compacting isn't turned on for this agent yet."): nothing was sent.
        return _json({"ok": False, "delivered": False, **info}, status=409)
    if instant and ok and info.get("interrupted"):
        log.info(f"AGENT-MESSAGE person -> {session}: typed now (interrupted; state was {info.get('state')}) "
                 f"{_caller_desc(request)}")
    elif instant and ok and info.get("queued_mid_turn"):
        log.info(f"AGENT-MESSAGE person -> {session}: typed mid-turn (state={info.get('state')}, "
                 f"queued by the CLI)" + (f"; interrupt failed: {info['interrupt_failed']} {_caller_desc(request)}"
                                         if info.get("interrupt_failed") else ""))
    elif instant and ok and info.get("interrupt_failed"):
        log.info(f"AGENT-MESSAGE person -> {session}: typed now, no Escape ({info['interrupt_failed']}; "
                 f"state was {info.get('state')}) {_caller_desc(request)}")
    hold_class = _person_hold_class(info) if (instant and not ok and not is_slash) else None
    if hold_class and clear_draft and not isinstance(info.get("cleared_draft"), str):
        # "Clear it and send mine" refused BEFORE the clear (a busy lock, a menu, a starting CLI): the draft is still
        # in the box, so a held row would only wait behind it. The live answer instead: nothing cleared, nothing typed.
        hold_class = None
    if hold_class:
        # A person's send is not bounced for a cause that clears on its own (_person_hold_class): the words are
        # kept durably and the router types them at the seat's next safe moment (the Stop hook and the gateway
        # both ask it for a pass). Causes that never clear by themselves keep the live answer below.
        why = f"{hold_class}: " + str(info.get("recheck") or info.get("activity") or info.get("reason"))
        origin = str(data.get("source") or "app").strip() or "app"
        try:
            msg_id = await asyncio.get_event_loop().run_in_executor(
                None, lambda: _hold_for_boundary(session, text, _name or _cls, origin,
                                                 hold_class=hold_class, hold_why=why))
        except Exception as e:  # noqa: BLE001 — never lie 'held' on a failed durable write
            log.warning(f"AGENT-MESSAGE person -> {session}: hold FAILED ({e!r}); busy: {why}")
            # 409 + busy, the answer the shipped clients already know (200/409/502): nothing was typed or stored.
            return _json({"ok": False, "delivered": False, "held": False, "busy": True, "hold_failed": str(e),
                          **info}, status=409)
        if idle_only:
            why = f"not a person surface, idle only; {why}"
        log.info(f"AGENT-MESSAGE person -> {session}: held-for-person {msg_id} "
                 f"(reason={info.get('reason')} state={info.get('state')}: {why})"
                 + (f" escape_sent turn_stopped={bool(info.get('turn_stopped'))} {_caller_desc(request)}"
                    if info.get("escape_sent") else ""))
        _schedule_person_kick(asyncio.get_event_loop())
        await _record_operator_message(request, session, text)
        return _json({"ok": True, "delivered": False, "held": True, "state": "held_for_boundary", "outcome": "held",
                      "message_id": msg_id, "held_reason": info.get("reason"), "hold_class": hold_class,
                      "agent_state": info.get("state"),
                      # An interrupt whose second look refused: the agent's step WAS stopped, the words are held.
                      **({"escape_sent": True, "turn_stopped": bool(info.get("turn_stopped"))}
                         if info.get("escape_sent") else {}),
                      # A "clear it and send mine" whose box WAS emptied before the refusal: say what went.
                      **({"cleared_draft": info["cleared_draft"]} if isinstance(info.get("cleared_draft"), str) else {}),
                      "activity": (IDLE_ONLY_HOLD_WORDS if idle_only
                                   else f"{info.get('activity') or hold_class}; {HELD_FOR_BOUNDARY_WORDS}"
                                   + (f" {CLEARED_THEN_HELD_WORDS}" if isinstance(info.get("cleared_draft"), str)
                                      else ""))},
                     status=PERSON_HOLD_STATUS)
    if not ok and info.get("reason") == "busy":
        # §9.6 P0: ONLY the pure mid-turn 'working' refusal converts to hold.
        # A stranded dict or an unsubmitted composer_text keeps the legacy 409
        # (binding 2) so v14's composer-holds branch keeps rendering.
        mid_turn_working = (info.get("state") == "working"
                            and not info.get("stranded")
                            and not info.get("composer_text"))
        if instant and is_slash:
            log.warning(f"AGENT-MESSAGE person -> {session}: slash command not held, 409 "
                        f"({(_slash_lines(text) or _normalised_lines(text))[0][:20]!r}, state={info.get('state')}) {_caller_desc(request)}")
        elif instant:
            log.info(f"AGENT-MESSAGE person -> {session}: refused 409, not held "
                     f"(state={info.get('state')}: {info.get('recheck') or info.get('activity') or ''})"
                     + (f" escape_sent turn_stopped={bool(info.get('turn_stopped'))} {_caller_desc(request)}"
                        if info.get("escape_sent") else ""))
            words = _person_refusal_words(info)
            if words:
                info = {**info, "detector_activity": info.get("activity") or "", "activity": words}
        if held_supported and mid_turn_working and not instant and not is_slash:
            origin = str(data.get("source") or "app").strip() or "app"
            try:
                msg_id = await asyncio.get_event_loop().run_in_executor(
                    None, lambda: _hold_for_boundary(session, text, _name or _cls, origin))
            except Exception as e:  # noqa: BLE001 — never lie 'held' on a failed durable write
                return _json({"ok": False, "busy": True, "hold_failed": str(e), **info},
                             status=409)
            await _record_operator_message(request, session, text)
            return _json({"ok": True, "delivered": False, "held": True, "outcome": "held",
                          "state": "held_for_boundary", "message_id": msg_id},
                         status=200)
        return _json({"ok": False, "busy": True, **info}, status=409)
    if not ok and info.get("reason") == "unverified_submit" and info.get("escape_sent"):
        # Whatever happens to the words next (held, returned, 502), the Escape that went is on record with its caller.
        log.info(f"AGENT-MESSAGE person -> {session}: submit unverified after an Escape "
                 f"(turn_stopped={bool(info.get('turn_stopped'))}, cleared={bool(info.get('cleared'))}) "
                 f"{_caller_desc(request)}")
    if not ok and info.get("reason") == "unverified_submit" and info.get("cleared"):
        # Our words were cleared out of the composer unsubmitted (gm msg_2291dee3): never drop them.
        # A "held"-capable client gets them delivered at the next boundary; any other client gets
        # them back in text_returned to show or resend.
        if held_supported and not is_slash:
            origin = str(data.get("source") or "app").strip() or "app"
            try:
                msg_id = await asyncio.get_event_loop().run_in_executor(
                    None, lambda: _hold_for_boundary(session, text, _name or _cls, origin))
                await _record_operator_message(request, session, text)
                return _json({"ok": True, "delivered": False, "held": True, "cleared": True, "outcome": "held",
                              "state": "held_for_boundary", "message_id": msg_id,
                              **({"cleared_draft": info["cleared_draft"]}
                                 if isinstance(info.get("cleared_draft"), str) else {}),
                              **({"escape_sent": True, "turn_stopped": bool(info.get("turn_stopped"))}
                                 if info.get("escape_sent") else {})}, status=200)
            except Exception as e:  # noqa: BLE001 — the durable write only; text_returned still goes back
                info = {**info, "hold_failed": str(e)}
        return _json({"ok": False, "delivered": False, **info}, status=502)
    if ok:
        await _record_operator_message(request, session, text)
        # The honest outcome (what the person's surface shows): typed on an idle prompt, typed into a running turn
        # (the seat reads it at its next step), or Escape + typed (read at once). Held answers say "held" above.
        info = {**info, "outcome": ("interrupted" if info.get("interrupted")
                                    else "delivered-steer" if info.get("queued_mid_turn") else "delivered-now")}
        if info["outcome"] == "delivered-steer" and instant:   # a person's words only: the ledger is for send-now
            mid = await asyncio.get_event_loop().run_in_executor(None, lambda: _record_steered(session, text, info))
            if mid:
                info = {**info, "message_id": mid}
    elif instant and not is_slash and _person_refusal_words(info):
        info = {**info, "detector_activity": info.get("activity") or "", "activity": _person_refusal_words(info)}
    return _json({"ok": ok, "delivered": ok, **info},
                 status=200 if ok else 502)


def _record_steered(session, text, info):
    """A person's words typed into a running Claude Code turn: kept (scripts/steered_sends.py) so a later send-now can
    find exactly this message in the CLI's queue. Returns its id, or None (another runtime, a headless seat, or a
    ledger that cannot be written: the send already happened, so this never fails it). Never logs the words."""
    from scripts import steered_sends as SS
    try:
        if info.get("headless") or _status_runtime(_agent_status().get_agent_status(session) or {}) != "claude":
            return None
        ptr = info.get("chip_dodge_pointer")
        t = (text or "").rstrip("\r\n")
        return SS.record(ORCH_DIR, session, _chip_banner(t, ptr) if ptr else t)
    except Exception as e:  # noqa: BLE001 — bookkeeping, never the send
        log.warning(f"steered-send ledger write failed for {session}: {type(e).__name__}")
        return None


#: Send-now (POST /agent-send-now): how long the transcript is watched for the message to leave the queue after
#: the chord, how often, and the window around the ledger row's time its enqueue must fall in (the row is written
#: after the submit is verified, seconds after the CLI queued it; a later re-send of the same words falls outside).
SEND_NOW_POLL_S = 0.25
SEND_NOW_POLLS = 20                     # 5 s
SEND_NOW_SINCE_SLACK_S = 60.0
SEND_NOW_UNTIL_SLACK_S = 5.0
#: The full sentence a person reads for each refusal (nothing was sent in any of them).
SEND_NOW_REFUSALS = {
    "other-agent": "That message was sent to a different agent; nothing was sent.",
    "draft-in-composer": ("Text is typed in this agent's composer, and send-now would submit it too; "
                          "send or clear it first. Nothing was sent."),
    "terminal-attached": "Someone has this agent's terminal open; send it from there.",
    "composer-chip": "A pasted chip sits unsent in this agent's composer; nothing was sent.",
    "prompt-open": "A menu or permission prompt is open on this agent; nothing was sent.",
    "queue-unclear": "The agent's screen does not show exactly the queued messages; nothing was sent.",
    "no-transcript": "This agent's transcript could not be read, so its queue cannot be checked; nothing was sent.",
    "busy": "Another sender is typing into this agent right now; try again in a moment. Nothing was sent.",
    "send-failed": "The send-now keys could not reach the agent's pane; nothing was sent.",
    "not-a-person": "Only a person's own app can send a queued message now.",
}
_RECHECK_TO_REFUSAL = {"composer_text": "draft-in-composer", "stranded_chip": "composer-chip",
                       "permission_pending": "prompt-open", "no_composer": "prompt-open"}
SEND_NOW_HALF = ("Only the first of the two send-now keys reached the agent; its next keystroke may complete them. "
                 "The message may or may not go; nothing will be retried.")
SEND_NOW_UNKNOWN = ("The send-now keys went to the agent, but its transcript did not show the message leaving the "
                    "queue in time. It may still go; nothing will be retried.")


#: Someone is at the pane (a draft, an attached terminal): 423, never 409, which the dashboard reads elsewhere as
#: "already answered".
SEND_NOW_LOCKED = ("draft-in-composer", "terminal-attached")


def _send_now_refused(reason, status=None, **extra):
    status = status or (423 if reason in SEND_NOW_LOCKED else 409)
    return status, {"ok": False, "outcome": "refused", "reason": reason, "error": SEND_NOW_REFUSALS[reason], **extra}


def _screen_shows(screen_rows, text) -> bool:
    """The whole message, never a prefix: a row the CLI cut short ("…") cannot say which message it is. `screen_rows`
    are the message's rows as drawn (a wrap inside a word, e.g. at a hyphen in a URL, is no space)."""
    from scripts import claude_queue as Q
    return Q.same_wrapped(screen_rows, text)


def _pair_queued(session, message_id, people):
    """The ledger id of each other queued person-kind item, when this seat has exactly one unsent row that can be it:
    the same words, written within the send window after its enqueue. {item idx: id}; an item with no such row
    (another agent's mail typed into the turn, words typed at the terminal) has none. None when any pairing is
    ambiguous (two rows that could be one item, or one row that could be two items: the same words sent close
    together): which id went cannot be told, so the caller refuses rather than guess."""
    from scripts import claude_queue as Q
    from scripts import steered_sends as SS
    rows = [r for r in SS.unsent_for(ORCH_DIR, session) if r["id"] != message_id]
    out, claimed = {}, {}
    for it in people:
        if it["at"] is None:
            continue
        cands = [r["id"] for r in rows if Q.same_text(it["content"], r.get("text") or "")
                 and it["at"] - SEND_NOW_UNTIL_SLACK_S <= float(r.get("at") or 0) <= it["at"] + SEND_NOW_SINCE_SLACK_S]
        for c in cands:
            claimed[c] = claimed.get(c, 0) + 1
        if len(cands) > 1:
            return None
        if cands:
            out[it["idx"]] = cands[0]
    if any(n > 1 for n in claimed.values()):
        return None
    return out


def _send_now(session, message_id):
    """Submit a person's message that Claude Code holds in its own queue, with the CLI's own send-now chord
    (ctrl+x ctrl+s). Returns (http status, body). MEASURED on Claude Code 2.1.284 (docs/DELIVERY.md "Send now"):
    the chord submits the WHOLE queue and any typed draft, and it ends the current step early (a running command
    moves to the background; a reply being written is cut short). Every other queued message goes with it, in queue
    order (Shaw 2026-11-28: like Esc in Claude Code, never a refusal): the answer names the other ids that went
    (also_submitted) and the kinds of queued items with no id here (also_submitted_kinds), and each id that went is
    marked sent, so a later send-now for it answers already-sent. Nothing is sent unless, under the pane lock and
    immediately before the keys: the ledger row is this seat's, the transcript queue holds this message, no terminal
    is attached, the composer is empty and safe, and the screen shows exactly the queued messages, in order. After
    the keys, the transcript must show it leave the queue within SEND_NOW_POLLS x SEND_NOW_POLL_S, else 502 unknown,
    never a retry. From the moment the rows are marked, any failure is "unknown": the keys may have gone, so the
    answer never says nothing was sent."""
    import time as _time
    from scripts import claude_queue as Q
    from scripts import steered_sends as SS
    row = SS.get(ORCH_DIR, message_id)
    if row is None:
        return 404, {"ok": False, "outcome": "unknown-id", "message_id": message_id,
                     "error": "That message is not known here (older than a day, or never queued); nothing was sent."}
    if row.get("session") != session:
        return _send_now_refused("other-agent")
    if row.get("sent_at"):
        # It went with an earlier send-now's chord (the whole queue goes): never the keys again.
        return 200, {"ok": True, "outcome": "already-sent", "message_id": message_id}
    st = _agent_status().get_agent_status(session) or {}
    if _status_runtime(st) != "claude":
        return 501, {"ok": False, "outcome": "unsupported",
                     "error": "Send-now works only for Claude Code agents; this one has no such key."}
    reg = _load_json(ORCH_DIR / "registry.json") or {}
    _name, meta = _resolve_sess_meta(reg.get("agents", {}) if isinstance(reg, dict) else {}).get(session, (session, {}))
    path = _seat_transcript_path(session, meta)
    if not path:
        return _send_now_refused("no-transcript")
    at = float(row.get("at") or 0)
    # The CLI queued it before the gateway verified the submit and wrote the row: its enqueue sits just before the
    # row's time. A later re-send of the same words is never this message.
    window = {"since": at - SEND_NOW_SINCE_SLACK_S, "until": at + SEND_NOW_UNTIL_SLACK_S}
    text = row.get("text") or ""

    def screen_says_empty():
        """None when the screen shows the CLI's queue empty, else the refusal: positive evidence only. A screen that
        cannot be read, or a menu or permission dialog over the queue, says nothing; a row that merely fails to match
        exactly (a word the CLI wrapped mid-word) is no evidence the message is gone."""
        raw = _capture_pane(session, lines=0, ansi=True)
        if raw is None:
            return "queue-unclear"
        unsafe = _mid_turn_recheck(session, force=False, raw=raw)
        if unsafe and unsafe["why"] in ("no_composer", "permission_pending"):
            return "prompt-open"
        return "queue-unclear" if (Q.screen_queue(raw) or []) else None

    with _pane_guard(session) as held:
        if not held:
            return _send_now_refused("busy")
        with _session_send_lock(session):
            pic = Q.find(Q.read_rows(path), text, **window)
            item = pic["item"]
            if pic["matches"] > 1:
                # The same words queued twice around this send: which one is this message cannot be told.
                return _send_now_refused("queue-unclear")
            if item is None or item["left"]:
                # "Left" from the rows alone can be a dequeue paired wrongly (a tail that starts mid-queue), and "never
                # queued" can be a tail too short: either is said only when the screen shows nothing queued at all.
                refusal = screen_says_empty()
                if refusal:
                    return _send_now_refused(refusal)
                # Only a dequeue or an absorbed_mid_turn remove was measured as delivery; any other remove (a message
                # pulled back to edit) took it out of the queue without sending it.
                delivered = item is not None and Q.left_as_delivery(item)
                if delivered:
                    SS.mark_sent(ORCH_DIR, message_id)
                    _steer_delivered_note(session, [message_id])
                else:
                    SS.drop(ORCH_DIR, message_id)
                return 200, {"ok": True, "outcome": "already-sent" if delivered else "not-queued",
                             "message_id": message_id}
            fresh = SS.get(ORCH_DIR, message_id)          # re-read under the lock: a concurrent call may have marked it
            if fresh is None:
                return 404, {"ok": False, "outcome": "unknown-id", "message_id": message_id,
                             "error": "That message is not known here (older than a day, or never queued); "
                                      "nothing was sent."}
            if fresh.get("sent_at"):
                return 200, {"ok": True, "outcome": "already-sent", "message_id": message_id}
            if fresh.get("chorded_at"):
                # An earlier send-now sent the keys and could not confirm: never the keys twice for one message.
                return 502, {"ok": False, "state": "unknown", "outcome": "unknown", "message_id": message_id,
                             "error": SEND_NOW_UNKNOWN}
            # Every other person-kind message queued goes with it (the chord submits the whole queue).
            people = [o for o in pic["others"] if o["kind"] == "person"]
            queued = sorted([item] + people, key=lambda o: o["idx"])
            paired = _pair_queued(session, message_id, people)
            if paired is None:
                return _send_now_refused("queue-unclear")
            ids = [message_id] + [paired[o["idx"]] for o in people if o["idx"] in paired]
            if any((SS.get(ORCH_DIR, m) or {}).get("chorded_at") for m in ids[1:]):
                # An earlier send-now pressed the keys for a message still queued with this one: never the keys twice.
                return 502, {"ok": False, "state": "unknown", "outcome": "unknown", "message_id": message_id,
                             "error": SEND_NOW_UNKNOWN}
            if _client_attached(session):
                # A person at the terminal could type between the last look and the keys, and the chord would submit
                # that too (fails closed when tmux cannot say). They are at the pane: the chord is theirs to press.
                return _send_now_refused("terminal-attached")
            # THE LAST LOOK before the keys (measured: the chord submits a typed draft with the queue).
            raw = _capture_pane(session, lines=0, ansi=True)
            shown = Q.screen_queue_rows(raw or "")
            unsafe = _mid_turn_recheck(session, force=False, raw=raw if raw is not None else "")
            if unsafe:
                return _send_now_refused(_RECHECK_TO_REFUSAL.get(unsafe["why"], "prompt-open"))
            if (not shown or len(shown) != len(queued)
                    or not all(_screen_shows(s, q["content"]) for s, q in zip(shown, queued))):
                return _send_now_refused("queue-unclear")
            try:
                SS.mark_chorded(ORCH_DIR, ids)              # FAIL CLOSED: an unmarked chord could go twice
            except OSError:
                SS.unmark_chorded(ORCH_DIR, ids)
                return _send_now_refused("send-failed", status=502)
            unknown = {"ok": False, "state": "unknown", "outcome": "unknown", "message_id": message_id,
                       "error": SEND_NOW_UNKNOWN}
            try:
                if _tmux("send-keys", "-t", _st(session), "C-x").returncode != 0:
                    SS.unmark_chorded(ORCH_DIR, ids)            # tmux refused the first key: nothing reached the pane
                    return _send_now_refused("send-failed", status=502)
                keys_at = _time.time()
                if _tmux("send-keys", "-t", _st(session), "C-s").returncode != 0:
                    # ctrl+x went and ctrl+s did not: the CLI waits for the chord's second key, and the next key into
                    # the pane completes it. Nothing here can clear that safely; the answer says so.
                    log.warning(f"SEND-NOW {session} {message_id}: ctrl+s refused after ctrl+x (chord half-pressed)")
                    return 502, {**unknown, "error": SEND_NOW_HALF}
                for _ in range(SEND_NOW_POLLS):
                    _time.sleep(SEND_NOW_POLL_S)
                    rows = Q.read_rows(path)
                    now = Q.find(rows, text, **window)
                    left = bool(now["item"] and now["item"]["left"])
                    still = {(o["content"], o["at"]) for o in now["others"]}  # never by row index: the tail moves
                    # The chord submits the whole queue: wait until every queued message has left, not just this one
                    # (the rows land one by one). At the last poll, what has left is what the answer names; a message
                    # still queued keeps its mark, so it never gets the keys again.
                    if left and (any((o["content"], o["at"]) in still for o in people) and _ < SEND_NOW_POLLS - 1):
                        continue
                    if left:
                        gone = [o for o in pic["others"] if (o["content"], o["at"]) not in still]
                        went_ids = [paired[o["idx"]] for o in gone if o["idx"] in paired]
                        kinds = sorted({o["kind"] if o["kind"] != "person" else "message"
                                        for o in gone if o["idx"] not in paired})
                        try:
                            SS.mark_sent(ORCH_DIR, [message_id] + went_ids)
                        except OSError as e:                # the messages went: the answer says so all the same
                            log.warning(f"SEND-NOW {session} {message_id}: ledger mark failed ({type(e).__name__})")
                        _steer_delivered_note(session, [message_id] + went_ids)
                        return 200, {"ok": True, "outcome": "delivered-now", "message_id": message_id,
                                     "step_ended": Q.step_ended(rows, now["item"], since=keys_at - 1.0),
                                     "also_submitted": went_ids, "also_submitted_kinds": kinds}
                return 502, unknown
            except Exception as e:  # noqa: BLE001 — the keys may have gone: unknown, never "nothing was sent"
                log.warning(f"SEND-NOW {session} {message_id}: failed after the mark ({type(e).__name__}); unknown")
                return 502, unknown


async def handle_agent_send_now(request):
    """POST /agent-send-now {session, message_id} -> submit a person's message Claude Code already holds in its queue
    (outcome delivered-steer, the id from that send's answer), and every other message queued with it. 200 {outcome:
    delivered-now | already-sent | not-queued, step_ended?, also_submitted? (the other ids that went),
    also_submitted_kinds?}; 409 {outcome: refused, reason, error} when the pane is not safe (423 when someone is at the pane: a draft, an attached terminal); 501 unsupported for another runtime or a headless seat; 502 {state: unknown} when the
    keys went and the leaving was not seen. A person's surface only. See _send_now."""
    import asyncio
    from scripts import steered_sends as SS
    if not _authorized(request):
        return _json({"ok": False, "error": "unauthorized"}, status=401)
    try:
        data = await request.json()
    except Exception:
        return _json({"ok": False, "error": "bad json"}, status=400)
    session = str((data or {}).get("session", "")).strip()
    message_id = str((data or {}).get("message_id", "")).strip()
    if not session or not SS.valid_id(message_id):
        return _json({"ok": False, "error": "session and a message_id from a delivered-steer send are required"},
                     status=400)
    refusal = _protected_refusal(request, session)
    if refusal is not None:
        return _json(refusal, status=403)
    if not _person_surface(request):
        log.info(f"SEND-NOW -> {session} {message_id}: refused, not a person's surface {_caller_desc(request)}")
        status, body = _send_now_refused("not-a-person", status=403)
        return _json(body, status=status)
    if _headless_seat_for(session):
        return _json({"ok": False, "outcome": "unsupported",
                      "error": "This agent runs without a terminal pane, so it has no send-now key."}, status=501)
    if session not in _tmux_session_names():
        return _json({"ok": False, "error": "no such session"}, status=404)
    status, body = await asyncio.get_event_loop().run_in_executor(None, lambda: _send_now(session, message_id))
    log.info(f"SEND-NOW person -> {session} {message_id}: {body.get('outcome')} {body.get('reason') or ''} "
             f"{body.get('step_ended') or ''} {_caller_desc(request)}")
    return _json(body, status=status)


# ── A queued message reached the agent: the delivered event (gm msg_87f564c9, 2026-12-22) ─────────────────────────
# A delivered-steer message waits in the CLI's queue until the turn absorbs it or ends. The person's bubble shows a
# Queued chip until then, and nothing told the app or the web when it went. The watcher below reads each seat that has
# an unsent steered row, marks the row sent when the transcript shows the message leave the queue BY BEING SENT and
# the screen no longer draws it, and keeps a short ring of those deliveries. The ring rides on what clients already
# listen to: GET /events (the app) carries "delivered", and GET /agents carries each seat's steer_delivered (the API
# turns it into its status-stream `send` event for the web). Never a poll for UI state: GET /agent-message-state is the
# read-only fallback a client calls ONCE on reconnect or foreground. No words ever leave here, only ids and times.

STEER_WATCH_S = 2.0
#: A row older than this is not looked for any more (it keeps its chip until a send-now or the day-old prune).
STEER_WATCH_MAX_AGE_S = 30 * 60
#: How much of the transcript's end the watcher reads: send-now's own tail (claude_queue.TAIL_BYTES), so the two never
#: disagree about what a tail shows. An enqueue older than this is not found, and its row is left unsent (closed, never a
#: guess). A full read happens only when a queue row lands or a screen retry is due.
STEER_WATCH_TAIL_BYTES = 8 * 1024 * 1024
#: Deliveries kept in memory, and how far back a reader is shown.
STEER_DELIVERED_KEEP_S = 600
STEER_DELIVERED_SHOW_S = 120

_steer_delivered = {"seq": 0, "items": []}       # items: {seq, session, message_id, at}
_steer_delivered_lock = _threading.Lock()
#: session -> the last read that marked nothing: {path, end (a row boundary), ids, retry_at, wait (the retry gap)}.
_steer_watch_seen = {}


def _steer_delivered_note(session, message_ids, at=None):
    """Record that these queued messages went (each id once; a later note for the same id is ignored)."""
    import time as _time
    at = _time.time() if at is None else at
    with _steer_delivered_lock:
        known = {it["message_id"] for it in _steer_delivered["items"]}
        for mid in message_ids:
            if mid in known:
                continue
            known.add(mid)
            _steer_delivered["seq"] += 1
            _steer_delivered["items"].append({"seq": _steer_delivered["seq"], "session": str(session),
                                              "message_id": mid, "at": at})
        cut = at - STEER_DELIVERED_KEEP_S
        _steer_delivered["items"] = [it for it in _steer_delivered["items"] if it["at"] >= cut]


def _steer_delivered_since(after_seq=0, now=None, session=None):
    """(newest seq, the deliveries shown now that came after after_seq), optionally for one session."""
    import time as _time
    now = _time.time() if now is None else now
    with _steer_delivered_lock:
        seq = _steer_delivered["seq"]
        items = [dict(it) for it in _steer_delivered["items"]
                 if it["seq"] > after_seq and now - it["at"] <= STEER_DELIVERED_SHOW_S
                 and (session is None or it["session"] == session)]
    return seq, items


def _steer_screen_agrees(session, gone, still_open):
    """The rows the transcript says went, less any the screen still draws, or None when the screen cannot be trusted:
    unreadable, a menu or permission dialog over the queue, or a queued row on screen that is none of the messages the
    transcript still holds (a row cut short, or a tail that misread the queue). Positive evidence only."""
    from scripts import claude_queue as Q
    raw = _capture_pane(session, lines=0, ansi=True)
    if raw is None:
        return None
    unsafe = _mid_turn_recheck(session, force=False, raw=raw)
    if unsafe and unsafe["why"] in ("no_composer", "permission_pending"):
        return None
    shown = Q.screen_queue_rows(raw) or []
    if any(not any(Q.same_wrapped(s, o["content"]) for o in still_open) for s in shown):
        return None
    return [r for r in gone if not any(Q.same_wrapped(s, r.get("text") or "") for s in shown)]


def _line_end_at(path, size):
    """The offset just after the last newline at or before `size` (0 when there is none in the last 4 MB): where a
    later read can start on a whole row."""
    try:
        with open(path, "rb") as fh:
            pos = size
            while pos > 0 and size - pos < 4 * 1024 * 1024:
                start = max(0, pos - 65536)
                fh.seek(start)
                block = fh.read(pos - start)
                i = block.rfind(b"\n")
                if i >= 0:
                    return start + i + 1
                pos = start
    except OSError:
        pass
    return 0


def _steer_new_queue_rows(path, start, size):
    """True when the bytes written since `start` (a row boundary) hold a queue row, or cannot be read: only a queue
    row (a dequeue, a remove) can say a queued message went."""
    if size - start > STEER_WATCH_TAIL_BYTES:
        return True
    try:
        with open(path, "rb") as fh:
            fh.seek(start)
            return b'"queue-operation"' in fh.read(size - start)
    except OSError:
        return True


#: A screen that could not be trusted (a dialog over the queue, a row cut short) or that still draws a message the
#: transcript says went (it redraws a moment after the row is written) is looked at again this soon, then twice as long
#: after each look that still cannot say, up to STEER_SCREEN_RETRY_MAX_S (a dialog left open for half an hour is not
#: a full transcript read every few seconds).
STEER_SCREEN_RETRY_S = 5.0
STEER_SCREEN_RETRY_MAX_S = 60.0


def _steer_watch_tick(now=None):
    """One pass: every seat with an unsent steered row. Returns the ids marked sent. A seat whose rows are unchanged is
    read again only when its transcript gained a queue row since the last read (or a screen it could not trust is due
    another look): a running turn grows the transcript every second, and reading its tail that often is not free."""
    import time as _time
    from scripts import claude_queue as Q
    from scripts import steered_sends as SS
    now = _time.time() if now is None else now
    rows = SS.unsent_recent(ORCH_DIR, STEER_WATCH_MAX_AGE_S, now=now)
    by = {}
    for r in rows:
        by.setdefault(r.get("session") or "", []).append(r)
    for s in list(_steer_watch_seen):
        if s not in by:
            _steer_watch_seen.pop(s, None)
    if not by:
        return []
    reg = _load_json(ORCH_DIR / "registry.json") or {}
    metas = _resolve_sess_meta(reg.get("agents", {}) if isinstance(reg, dict) else {})
    marked = []
    for session, rs in by.items():
        path = _seat_transcript_path(session, metas.get(session, (session, {}))[1])
        if not path:
            continue
        try:
            size = os.path.getsize(path)
        except OSError:
            continue
        ids = tuple(r["id"] for r in rs)
        prev = _steer_watch_seen.get(session)
        if prev and prev["path"] == str(path) and prev["ids"] == ids and size >= prev["end"]:
            retry = prev["retry_at"] is not None and now >= prev["retry_at"]
            if not retry and not _steer_new_queue_rows(path, prev["end"], size):
                prev["end"] = _line_end_at(path, size)  # those rows hold no queue row: never searched again
                continue
        end = _line_end_at(path, size)
        tx = Q.read_rows(path, tail_bytes=STEER_WATCH_TAIL_BYTES)
        gone = []
        for r in rs:
            at = float(r.get("at") or 0)
            pic = Q.find(tx, r.get("text") or "", since=at - SEND_NOW_SINCE_SLACK_S, until=at + SEND_NOW_UNTIL_SLACK_S)
            if pic["matches"] == 1 and pic["item"] and Q.left_as_delivery(pic["item"]):
                gone.append(r)
        retry_at, wait = None, None
        if gone:
            still_open = [it for it in Q.queue_items(tx) if it["left"] is None and it["kind"] == "person"]
            agreed = _steer_screen_agrees(session, gone, still_open)
            if agreed is None or len(agreed) < len(gone):
                # the screen may not have redrawn yet: look again soon, and less often while it still cannot say
                same = prev and prev["path"] == str(path) and prev["ids"] == ids and prev.get("wait")
                wait = min(prev["wait"] * 2, STEER_SCREEN_RETRY_MAX_S) if same else STEER_SCREEN_RETRY_S
                retry_at = now + wait
            gone = agreed or []
        if not gone:
            _steer_watch_seen[session] = {"path": str(path), "end": end, "ids": ids, "retry_at": retry_at, "wait": wait}
            continue
        mids = [r["id"] for r in gone]
        try:
            SS.mark_sent(ORCH_DIR, mids, now=now)
        except OSError as e:
            log.warning(f"STEER-DELIVERED {session}: ledger mark failed ({type(e).__name__})")
            continue
        _steer_delivered_note(session, mids, at=now)
        log.info(f"STEER-DELIVERED {session}: {' '.join(mids)}")
        marked += mids
    return marked


_STEER_STOP_KEY = None
_STEER_TASK_KEY = None


def _steer_keys():
    global _STEER_STOP_KEY, _STEER_TASK_KEY
    if _STEER_STOP_KEY is None:
        import asyncio
        from aiohttp import web
        _STEER_STOP_KEY = web.AppKey("steer_watch_stop", asyncio.Event)
        _STEER_TASK_KEY = web.AppKey("steer_watch_task", asyncio.Task)
    return _STEER_STOP_KEY, _STEER_TASK_KEY


async def _steer_watch_loop(app):
    import asyncio
    stop = app[_steer_keys()[0]]
    loop = asyncio.get_event_loop()
    failed = None
    while not stop.is_set():
        try:
            await asyncio.wait_for(stop.wait(), STEER_WATCH_S)
            break
        except asyncio.TimeoutError:
            pass
        try:
            await loop.run_in_executor(None, _steer_watch_tick)
            failed = None
        except Exception as e:  # noqa: BLE001 — the next pass tries again; logged once per kind of failure
            if type(e).__name__ != failed:
                failed = type(e).__name__
                log.warning(f"steer-delivered watcher pass failed: {failed}")


async def _start_steer_watch(app):
    import asyncio
    stop_key, task_key = _steer_keys()
    app[stop_key] = asyncio.Event()
    app[task_key] = asyncio.ensure_future(_steer_watch_loop(app))


async def _stop_steer_watch(app):
    import asyncio
    stop_key, task_key = _steer_keys()
    if app.get(stop_key) is not None:
        app[stop_key].set()
    task = app.get(task_key)
    if task is None or task.done():
        return
    try:
        await asyncio.wait_for(asyncio.shield(task), 5)
    except (asyncio.TimeoutError, asyncio.CancelledError):
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


#: GET /agent-message-state answers, from the steered-sends ledger. A row dropped (pulled back from the queue, or
#: older than a day) reads unknown: the ledger keeps no record of it.
MESSAGE_STATES = ("queued", "sent", "unknown")


def _message_state(session, message_id):
    from scripts import steered_sends as SS
    row = SS.get(ORCH_DIR, message_id)
    if row is None or row.get("session") != session:
        return {"state": "unknown"}
    if row.get("sent_at"):
        return {"state": "sent", "sent_at": float(row["sent_at"])}
    return {"state": "queued"}


async def handle_agent_message_state(request):
    """GET /agent-message-state?session=&message_id= -> {session, message_id, state: queued | sent | unknown, sent_at?}
    for a delivered-steer message. Read-only (never marks the ledger, never reads a screen). The fallback a client
    calls ONCE on reconnect or foreground to settle a Queued chip; the live answer is the delivered event."""
    import asyncio
    from scripts import steered_sends as SS
    if not _authorized(request):
        return _json({"ok": False, "error": "unauthorized"}, status=401)
    session = str(request.query.get("session", "")).strip()
    message_id = str(request.query.get("message_id", "")).strip()
    if not session or not SS.valid_id(message_id):
        return _json({"ok": False, "error": "session and a message_id from a delivered-steer send are required"},
                     status=400)
    refusal = _protected_refusal(request, session)
    if refusal is not None:
        return _json(refusal, status=403)
    st = await asyncio.get_event_loop().run_in_executor(None, lambda: _message_state(session, message_id))
    return _json({"ok": True, "session": session, "message_id": message_id, **st})


async def _record_operator_message(request, session, text):
    """The away card's message anchor (gm msg_71cd9caa): one ledger row per DELIVERED or HELD send, never a
    refused one. Off the event loop (file write, rotation, secret scan). Best effort: a ledger that cannot be
    written never fails the send that already happened."""
    import asyncio
    device, surface = _answer_device(request), request.headers.get("X-Surface")

    person = _is_person_surface(request)

    def _write():
        import away as AW
        AW.record_message(ORCH_DIR, session, text, device=device, surface=surface, scan=_away_scan,
                          person=person)
    try:
        await asyncio.get_event_loop().run_in_executor(None, _write)
    except Exception as e:  # noqa: BLE001 — bookkeeping, never a gate
        log.warning(f"operator-actions ledger write failed: {e!r}")


#: Detector states (read off the TUI's screen while in Dev) in which Back to chat would cut something.
DEV_EXIT_BLOCKING_STATES = frozenset({"working", "thinking", "waiting_permission", "stranded_input",
                                      "queued_input", "stalled"})


async def handle_agent_dev(request):
    """POST /agent-dev {session, on: bool, force?} -> a headless seat's Dev round trip.
    on=true: its headless process closes (from idle only) and its TUI starts in the pane, same session,
    same environment (scripts/seat_supervisor.py cmd_dev). on=false (Back to chat): the TUI exits by its
    own /exit and the headless process starts again; refused while the TUI is mid-turn, holding a menu
    or a typed draft (its screen says so), unless force. 404 for a seat that is not headless."""
    import asyncio
    import headless_switch
    if not _authorized(request):
        return _json({"ok": False, "error": "unauthorized"}, status=401)
    try:
        data = await request.json()
    except Exception:
        return _json({"ok": False, "error": "bad json"}, status=400)
    session = str((data or {}).get("session", "")).strip()
    if not session or not isinstance((data or {}).get("on"), bool):
        return _json({"ok": False, "error": "session and on (true|false) required"}, status=400)
    refusal = _protected_refusal(request, session)
    if refusal is not None:
        return _json(refusal, status=403)
    seat = headless_switch.headless_seat(session, orch_dir=ORCH_DIR, include_dev=True)
    if not seat:
        return _json({"ok": False, "error": "not a headless seat"}, status=404)
    loop = asyncio.get_event_loop()
    if not data["on"] and headless_switch.in_dev(seat, orch_dir=ORCH_DIR) and not data.get("force"):
        # Busy = what the TUI shows and what its hooks said (a turn, a menu or permission, a typed draft), never
        # the process-activity deriver: a TUI that has just started reads busy there while it idles at its prompt.
        st = await loop.run_in_executor(None, lambda: _agent_status().get_agent_status(session, deriver=False))
        if (st or {}).get("state") in DEV_EXIT_BLOCKING_STATES:
            return _json({"ok": False, "busy": True, "state": _STATE_MAP.get(st.get("state"), st.get("state")),
                          "error": "the agent is busy in the terminal: let it finish (or send force)"},
                         status=409)
    cmd = "dev" if data["on"] else "chat"
    try:
        out = await loop.run_in_executor(
            None, lambda: headless_switch.request(seat, {"cmd": cmd}, orch_dir=ORCH_DIR, timeout=45.0))
    except headless_switch.SupervisorDown as e:
        return _json({"ok": False, "error": "headless supervisor not running", "detail": str(e)}, status=503)
    log.info(f"AGENT-DEV {session} {cmd}: {out}")
    if out.get("ok"):
        return _json({"ok": True, "mode": "dev" if data["on"] else "chat", **out})
    return _json({"ok": False, **out}, status=409 if out.get("reason") == "busy" else 502)


async def handle_agent_interrupt(request):
    """POST /agent-interrupt {session} -> send Escape to a WORKING agent (the
    app's stop button). Gated the opposite way from inject: only allowed while
    the agent is mid-turn — Esc on an idle composer could clear typed text."""
    if not _authorized(request):
        return _json({"ok": False, "error": "unauthorized"}, status=401)
    try:
        data = await request.json()
    except Exception:
        return _json({"ok": False, "error": "bad json"}, status=400)
    session = str(data.get("session", "")).strip()
    if not session:
        return _json({"ok": False, "error": "session required"}, status=400)
    if session not in _tmux_session_names():
        return _json({"ok": False, "error": "no such session"}, status=404)
    import asyncio
    st = await asyncio.get_event_loop().run_in_executor(None, _agent_status().get_agent_status, session)
    if st.get("state") not in ("working", "thinking"):
        return _json({"ok": False, "error": "not mid-turn",
                      "state": _STATE_MAP.get(st.get("state"), st.get("state"))}, status=409)
    hl_seat = _headless_seat_for(session)
    if hl_seat:
        # A headless seat's turn is stopped by the CLI's own interrupt control request (through its
        # supervisor), not an Esc into a pane that holds no TUI. The turn ends with a result event,
        # so its state goes back to idle without a hook marker.
        import asyncio
        import headless_switch
        try:
            out = await asyncio.get_event_loop().run_in_executor(
                None, lambda: headless_switch.request(hl_seat, {"cmd": "interrupt"}))
        except headless_switch.SupervisorDown as e:
            return _json({"ok": False, "error": "headless supervisor not running", "detail": str(e)},
                         status=503)
        return _json({"ok": bool(out.get("ok")), "interrupted": bool(out.get("ok")), "headless": True,
                      "hook_cleared": False}, status=200 if out.get("ok") else 502)
    # Under the per-session send lock (off the loop): an interrupt send (_interrupt_turn) holds it while it
    # presses Escape and waits, so a stop-button tap at the same moment cannot add a SECOND Escape (two on an
    # idle prompt open the CLI's previous-message picker).
    import asyncio as _asyncio

    def _esc():
        with _session_send_lock(session):
            # The wait for the lock can be seconds (an interrupt send holds it): the "mid-turn" read above is
            # stale by now. Look again under the lock, the way the send path does. Escape goes onto the anchored
            # spinner (whatever the input box holds: the stop button's long-standing behaviour), or when only the
            # whole-screen read sees a turn and the input box is EMPTY (a layout the anchored read misses must
            # still be stoppable). Three refusals, no Escape: an unreadable screen; a screen where nothing reads
            # as a turn; a whole-screen-only read with text in the box (Escape on a draft is not measured).
            raw = _capture_pane(session, lines=0, ansi=True)
            scr = _strip_ansi(raw or "")
            if not scr:
                return None                                   # an unreadable screen is not a turn: no blind Escape
            if not _turn_above_composer(scr):
                if not _pane_shows_active_turn(scr):
                    return None                               # nothing reads as a turn: no Escape onto an idle prompt
                if _typed_on_prompt_line(raw):
                    return None                               # only the whole screen reads a turn AND a draft sits in
                                                              # the box: Escape on a draft was not measured; keep it
            return _tmux("send-keys", "-t", _st(session), "Escape")
    r = await _asyncio.get_event_loop().run_in_executor(None, _esc)
    if r is None:
        return _json({"ok": False, "error": "not mid-turn",
                      "detail": "no running turn on the screen when the stop button reached the pane (or the screen "
                                "could not be read, or only the whole-screen read saw a turn and the input box holds "
                                "text)"}, status=409)
    # Stop-button linger fix (the operator field report 2026-08-18): a user interrupt
    # never fires the CLI Stop hook, so the pane's hook event stays 'working'
    # and the detector reports "Active turn" for up to HOOK_WORKING_TTL_S
    # (300s) — holding queued/held mail. The interrupt source KNOWS the turn
    # ended: record an authoritative Stop/idle pane event. Safe: the hook
    # override only applies when the screen reads idle, so this can never mask
    # a turn the Escape failed to stop (screen-working always wins).
    hook_cleared = False
    if r.returncode == 0:
        try:
            hook_cleared = bool(_agent_status().mark_turn_interrupted(session))
        except Exception:  # noqa: BLE001 — never break the interrupt response
            hook_cleared = False
    return _json({"ok": r.returncode == 0, "interrupted": r.returncode == 0,
                  "hook_cleared": hook_cleared})


def _orchestra_root():
    from pathlib import Path as _P
    return _P(os.environ.get("ORCHESTRA_ROOT", str(_P(__file__).resolve().parents[1])))


def _seat_for_session(session):
    """(root name, registry record, runtime, current model id) for a live tmux session. The
    runtime is the live process's when the detector knows it, else the record's."""
    reg = _load_json(ORCH_DIR / "registry.json") or {}
    name, meta = _resolve_sess_meta(reg.get("agents", {}) if isinstance(reg, dict) else {}).get(
        session, (session, {}))
    st = _agent_status().get_agent_status(session) or {}
    runtime = (st.get("process") or {}).get("runtime") or meta.get("runtime") or None
    stored = _str_or_none(meta.get("model"))
    if (runtime or "").lower() != "claude":
        return name, meta, runtime, stored
    # The stored model is the next spawn's; the seat runs what its transcript says (a drop or a
    # person's own /model can be ahead of the registry projection). scripts/agent_model.py: live_model.
    from scripts import agent_model as AM
    try:
        seen = AM.transcript_model(_seat_transcript_path(session, meta))
    except Exception:  # noqa: BLE001 — an unreadable transcript is no reading
        seen = None
    root = _orchestra_root()
    ids = lambda: [r["id"] for r in AM.load_catalog("claude", root / "config" / "providers.json", root / "state")]
    return name, meta, runtime, AM.live_model(stored, seen, _last_switch(session), ids)


def _last_switch(session):
    """The gateway's last switch record for this session (agent_model_pending), None when unreadable."""
    from scripts import agent_model_pending as AMP
    try:
        return AMP.last(AMP.state_path(ORCH_DIR), session)
    except Exception:  # noqa: BLE001
        return None


def _pane_session_ids(session):
    """The CLI session ids the pane-events files (written by the shipped hooks) carry for this
    tmux session's panes."""
    r = _tmux("list-panes", "-t", f"={session}", "-F", "#{pane_id}")
    if r.returncode != 0:
        return []
    out = []
    for pane in r.stdout.split():
        ev = _load_json(ORCH_DIR / "state" / "agent-events" / "panes" / f"{pane.lstrip('%')}.json") or {}
        sid = ev.get("session_id") if isinstance(ev, dict) else None
        if isinstance(sid, str) and re.fullmatch(r"[0-9a-fA-F-]{36}", sid):
            out.append(sid)
    return out


def _seat_session_ids(session, meta=None):
    """The pane's session ids, then the seat record's (Codex hooks record no session id; the
    seat row carries the rollout's uuid)."""
    out = _pane_session_ids(session)
    sid = (meta or {}).get("session_id")
    if isinstance(sid, str) and re.fullmatch(r"[0-9a-fA-F-]{36}", sid) and sid not in out:
        out.append(sid)
    return out


def _seat_transcript_path(session, meta=None):
    """The Claude transcript the pane is writing: <config dir>/projects/*/<sid>.jsonl for the
    pane's (or the seat's) session id. None until both are known."""
    from scripts import agent_model as AM
    projects = AM.claude_settings_path().parent / "projects"
    for sid in _seat_session_ids(session, meta):
        hits = sorted(projects.glob(f"*/{sid}.jsonl"), key=lambda q: q.stat().st_mtime)
        if hits:
            return hits[-1]
    return None


def _seat_codex_rollout(session, meta=None):
    """The Codex rollout the seat is writing: the seat record's session id first (rotation
    writes the live rollout's uuid there, and codex hooks record none in pane events), then the
    pane's."""
    from scripts import agent_model_codex as AMC
    sids = _seat_session_ids(session, meta)
    own = (meta or {}).get("session_id")
    if own in sids:
        sids = [own] + [x for x in sids if x != own]
    for sid in sids:
        p = AMC.rollout_for_sid(sid)
        if p:
            return p
    return None


def _is_person_surface(request):
    """A paired device's own token, or a caller that says it is a person's surface (X-Actor
    operator|interactive|app). The bare fleet token alone, or an automation actor, is not:
    agents hold that token. Same rule as Deliver now."""
    cls, _name = _parse_actor(request)
    _ran, principal = _resolved_principal(request)
    is_device = bool(principal) and principal.get("id") not in (None, "legacy")
    if cls == "automation":
        return False
    return is_device or cls in ("operator", "interactive", "app")


def _public_tree(node, all_finished):
    """A tree as clients get it: transcript_path (absolute host paths) dropped at every depth, and
    all_finished on the root (the same shape as /api/agents/:id/tree, api/src/routes/agent-tree.ts)."""
    def strip(n):
        out = {k: v for k, v in n.items() if k not in ("transcript_path", "children")}
        out["children"] = [strip(c) for c in n.get("children") or []]
        return out
    return {**strip(node), "all_finished": all_finished}


async def handle_agent_tree(request):
    """GET /agent-tree?session=<seat>[&all=1] -> {"ok": true, "tree": <node>}: the seat's Claude subagents at
    every depth, scripts/agent_tree.py's JSON contract (the API serves the same at /api/agents/:id/tree).
    For the phone, watch and Quest: who is working on what, not just a count. all=1 keeps every finished
    node, not just the last hour's. 404 when the seat has no Claude session on this box."""
    import asyncio
    if not _authorized(request):
        return _json({"ok": False, "error": "unauthorized"}, status=401)
    session = request.query.get("session", "").strip()
    if not session:
        return _json({"ok": False, "error": "session required"}, status=400)
    # A headless seat is known by its switch, not by tmux (the same rule as /agent-message): its Claude session
    # and subagents are real while it has no pane. Only a known seat name is ever looked up.
    seat = _headless_seat_for(session)
    if not seat and session not in _tmux_session_names():
        return _json({"ok": False, "error": "no such session"}, status=404)
    target = seat or session
    all_finished = request.query.get("all") == "1"

    def _snap():
        from scripts import agent_tree
        trees = agent_tree.snapshot(target, all_finished=all_finished)
        return trees[0] if trees else None
    tree = await asyncio.get_event_loop().run_in_executor(None, _snap)
    if tree is None:
        return _json({"ok": False, "error": "no Claude session for this seat"}, status=404)
    return _json({"ok": True, "tree": _public_tree(tree, all_finished)})


_SAFE_AGENT_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")     # api/src/lib/agentPaths.ts SAFE_AGENT_ID
_SAFE_SUBAGENT_ID = re.compile(r"^[a-f0-9]{6,40}$")                   # chat-transcript.ts SAFE_SUBAGENT_ID


async def handle_subagent_transcript(request):
    """GET /subagent-transcript?agent=<seat>&id=<subagent>&limit= -> the API's v2 envelope of ONE subagent's
    own log, any depth: tap a node of /agent-tree and read what it is doing. Thin proxy to
    /api/agents/:id/subagents/:aid/transcript, exactly like /transcript (same auth, same API scope).
    Both ids are checked here because they go into the upstream URL path."""
    if not _authorized(request):
        return _json({"ok": False, "error": "unauthorized"}, status=401)
    agent = request.query.get("agent", "").strip()
    sub = request.query.get("id", "").strip()
    if not _SAFE_AGENT_ID.match(agent) or not _SAFE_SUBAGENT_ID.match(sub):
        return _json({"ok": False, "error": "agent and id required"}, status=400)
    try:
        limit = max(1, min(500, int(request.query.get("limit", 120))))
    except (TypeError, ValueError):
        limit = 120
    import aiohttp
    try:
        async with aiohttp.ClientSession() as s:
            async with s.get(f"{API_URL}/api/agents/{agent}/subagents/{sub}/transcript",
                             params={"limit": str(limit)},
                             timeout=aiohttp.ClientTimeout(total=15)) as r:
                return _json(await r.json(content_type=None), status=r.status)
    except Exception as e:  # noqa: BLE001 — surface cleanly to the app
        return _json({"ok": False, "error": f"api unreachable: {e}"}, status=502)


async def handle_agent_model(request):
    """GET /agent-model?session= -> which models this agent can switch to (the Arturo engine
    picker's shape: every row, available or not with a reason). PUT /agent-model {session,
    model, effort?} -> switch it: Claude live (`/model` typed into the idle pane, confirmed by the CLI's
    own "Set model to" line, the host's default model put back), every other runtime at its
    next rotation. scripts/agent_model.py has the why. `effort` (a level id) is applied too: Claude
    by `/effort <level>`, Codex in its picker (scripts/agent_effort.py), and kept for the next spawn."""
    import asyncio
    from scripts import agent_model as AM
    if not _authorized(request):
        return _json({"ok": False, "error": "unauthorized"}, status=401)
    if request.method == "PUT":
        try:
            data = await request.json()
        except Exception:
            return _json({"ok": False, "error": "bad json"}, status=400)
        if not isinstance(data, dict):
            return _json({"ok": False, "error": "bad json"}, status=400)
        session = str(data.get("session", "")).strip()
        model = str(data.get("model", "")).strip()
        if not session or not model:
            return _json({"ok": False, "error": "session and model required"}, status=400)
        effort = data.get("effort")
        if effort is not None and not (isinstance(effort, str) and re.fullmatch(r"[a-z]{1,16}", effort)):
            return _json({"ok": False, "error": "effort must be a level id"}, status=400)
    else:
        session = request.query.get("session", "").strip()
        if not session:
            return _json({"ok": False, "error": "session required"}, status=400)
    if session not in _tmux_session_names():
        return _json({"ok": False, "error": "no such session"}, status=404)
    loop = asyncio.get_event_loop()
    root, meta, runtime, current = await loop.run_in_executor(None, _seat_for_session, session)
    orch_root = _orchestra_root()
    catalog = await loop.run_in_executor(
        None, AM.load_catalog, (runtime or "").lower(), orch_root / "config" / "providers.json",
        orch_root / "state")
    desc = AM.describe(runtime, current, catalog, AM.off_runtimes())
    if request.method != "PUT":
        from scripts import agent_model_pending as AMP
        f = AMP.state_path(ORCH_DIR)
        def _read():       # file I/O: off the event loop
            try:
                out = {"pending": AMP.view(AMP.get(f, session)), "last_switch": AMP.last(f, session)}
            except AMP.StateUnreadable as e:
                out = {"pending": None, "last_switch": None, "pending_error": str(e)}
            return {**out, **_effort_view(session, root, runtime, desc)}
        extra = await loop.run_in_executor(None, _read)
        return _json({"ok": True, "session": session, **desc, **extra})

    fable_drop = _fable_drop(request, root, current, model, session)
    if isinstance(fable_drop, tuple):
        return _json(fable_drop[1], status=fable_drop[0])
    if not fable_drop and not _is_person_surface(request):
        return _json({"ok": False, "error": "a model is switched by a person: send X-Actor "
                      "operator|interactive|app, or use a paired device"}, status=403)
    refusal = None if fable_drop else _protected_refusal(request, session)
    if refusal is not None:
        return _json(refusal, status=403)
    if model not in desc["allowed"]:
        why = desc["unavailable"].get(model) or "not offered for this agent"
        return _json({"ok": False, "error": why}, status=422)
    if effort is not None:
        why = await loop.run_in_executor(None, _effort_refusal, session, runtime, desc, effort)
        if why:
            return _json({"ok": False, "error": why, "effort": effort}, status=422)
    by = _parse_actor(request)[1] or ((_resolved_principal(request)[1] or {}).get("label")) or "?"
    from scripts import agent_model_pending as AMP
    try:
        status, body = await loop.run_in_executor(
            None, lambda: _put_model(session, model, catalog, by, effort,
                                     revalidate=_fable_revalidate(model, session) if fable_drop else None,
                                     person=not fable_drop))
    except AMP.StateUnreadable as e:
        log.error(f"agent-model: {e}")
        return _json({"ok": False, "error": "the record of waiting switches cannot be read; nothing "
                      "changed", "detail": str(e)}, status=503)
    except AMP.LockBusy as e:
        log.warning(f"agent-model: {e}")
        return _json({"ok": False, "error": "another model switch for this agent is still in "
                      "progress; nothing changed, try again", "detail": str(e)}, status=503)
    return _json(body, status=status)


FABLE_DROP_ACTOR = ("automation", "limit-watch")


def _by_limit_watch(by):
    """A recorded switch's `by` that is limit-watch's automatic drop (also its green follow, 'limit-watch:follow-blue')."""
    return str(by or "").split(":", 1)[0] == FABLE_DROP_ACTOR[1]
FABLE_DROP_TARGET = "claude-opus-5-5[1m]"
FABLE_PROACTIVE_PCT = 95.0       # scripts/model_drop.py PROACTIVE_PCT
FABLE_READING_FRESH_S = 30 * 60


def _fable_drop(request, root, current, model, session=None):
    """The one automation allowed to switch a model (operator, 2026-11-26): limit_watch moving a seat
    that shows the Fable limit to Opus 5.5 (scripts/model_drop.py). False: not that caller, the
    person rule applies. True: allowed. (status, body): that caller, refused. Checked here, never
    trusted from the caller: the target is Opus 5.5, the seat's model is a Fable one, and the
    watcher's own limited-seat file holds a Fable credits row for this seat OR the shared login's fresh
    weekly-fable reading is at 95% or more. The way back is allowed too (_fable_return_refusal): to the
    Fable model the watcher recorded for this seat, after that window reset."""
    if _parse_actor(request) != FABLE_DROP_ACTOR:
        return False
    if model == FABLE_DROP_TARGET:
        return _fable_drop_refusal(root, current) or True
    if re.fullmatch(r"claude-fable-[a-z0-9.-]+(\[1m\])?", model or ""):
        return _fable_return_refusal(root, current, model=model, session=session) or True
    return 403, {"ok": False, "error": f"limit-watch may only switch a seat to {FABLE_DROP_TARGET} or back to its Fable model"}


def _fable_revalidate(model, session):
    """_put_model's `revalidate` for a limit-watch switch: the same checks, on the fresh read under the lock."""
    if model == FABLE_DROP_TARGET:
        return _fable_drop_refusal
    return lambda root, current, waiting=None: _fable_return_refusal(root, current, waiting, model=model,
                                                                      session=session)


def _shared_fable_reading():
    """(used_pct, resets_at, as_of) of the shared Claude login's fresh weekly-fable reading
    (state/usage/api-claude-<login>.json, written by usage_poll), else None."""
    acc = (_load_json(ORCH_DIR / "state" / "account_locations.json") or {}).get("accounts")
    login = next((a for a, r in acc.items() if isinstance(r, dict) and r.get("where") == "shared"), None) \
        if isinstance(acc, dict) else None
    if not (isinstance(login, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,64}", login)):
        return None
    u = _load_json(ORCH_DIR / "state" / "usage" / f"api-claude-{login}.json") or {}
    w = (u.get("windows") or {}).get("weekly-fable") if isinstance(u.get("windows"), dict) else None
    used = w.get("used_pct") if isinstance(w, dict) else None
    try:
        as_of = float(u.get("as_of") or 0)
    except (TypeError, ValueError):
        return None
    import time as _time
    if isinstance(used, bool) or not isinstance(used, (int, float)) or _time.time() - as_of > FABLE_READING_FRESH_S:
        return None
    reset = w.get("resets_at")
    return float(used), (float(reset) if isinstance(reset, (int, float)) and not isinstance(reset, bool) else None), as_of


def _person_pick_waiting(waiting, target):
    if waiting and waiting.get("model") not in (None, target):
        # a person's pick is waiting for the turn to end: theirs stands, never replaced by automation
        return 409, {"ok": False, "error": "a person's model pick is waiting for this seat",
                     "reason": "person_pick_waiting"}
    return None


def _fable_return_refusal(root, current, waiting=None, *, model, session=None):
    """None when limit-watch may switch this seat BACK to `model`, else (409, body): the seat is on Opus 5.5
    now, the watcher's record (state/limit_watch/model-drop.json) says it moved this seat off exactly that
    model, and a fresh reading taken after the recorded reset shows the weekly Fable window under 95%."""
    if current != FABLE_DROP_TARGET:
        return 409, {"ok": False, "error": f"not on {FABLE_DROP_TARGET}", "reason": "not_dropped", "current": current}
    drops = (_load_json(ORCH_DIR / "state" / "limit_watch" / "model-drop.json") or {}).get("dropped")
    rec = drops.get(re.sub(r"-g(?:en)?\d+$", "", str(root or ""))) if isinstance(drops, dict) else None
    if not (isinstance(rec, dict) and rec.get("from") == model and isinstance(rec.get("resets_at"), (int, float))):
        return 409, {"ok": False, "error": "no drop from that model on record for this seat", "reason": "no_drop"}
    from scripts import agent_model_pending as AMP
    last = AMP.last(AMP.state_path(ORCH_DIR), session) if session else None
    if not (isinstance(last, dict) and last.get("by") == FABLE_DROP_ACTOR[1] and last.get("model") == FABLE_DROP_TARGET):
        # a person (or anything else) switched this seat after the drop: theirs stands, never undone
        return 409, {"ok": False, "error": "the seat's last model switch was not the Fable drop", "reason": "moved_since"}
    import time as _time
    r = _shared_fable_reading()
    if r is None or r[0] >= FABLE_PROACTIVE_PCT or r[2] < float(rec["resets_at"]) or _time.time() < float(rec["resets_at"]):
        return 409, {"ok": False, "error": "the weekly Fable window has not reset", "reason": "not_reset"}
    return _person_pick_waiting(waiting, model)


def _fable_drop_refusal(root, current, waiting=None):
    """None when the Fable drop may go ahead on this seat state, else (409, body). Run before the
    switch lock (a cheap early answer) and AGAIN under it on the fresh read (_put_model's
    `revalidate`): a person may have switched the seat off Fable while this request waited."""
    if not re.search(r"fable", str(current or ""), re.I):
        return 409, {"ok": False, "error": "not on a Fable model", "reason": "not_fable", "current": current}
    rows = (_load_json(ORCH_DIR / "state" / "usage" / "limits.json") or {}).get("seats") or {}
    row = rows.get(re.sub(r"-g(?:en)?\d+$", "", str(root or ""))) if isinstance(rows, dict) else None
    banner = (isinstance(row, dict) and row.get("window") == "credits"
              and (not row.get("model") or re.search(r"fable", str(row["model"]), re.I)))
    reading = _shared_fable_reading()
    if not banner and not (reading is not None and reading[0] >= FABLE_PROACTIVE_PCT):
        return 409, {"ok": False, "error": "no Fable limit on record for this seat", "reason": "no_limit"}
    return _person_pick_waiting(waiting, FABLE_DROP_TARGET)


def _effort_how(session, runtime, desc):
    """'live' when a level picked for this agent is applied now (Claude by `/effort`, Codex in its
    picker, a headless seat through its supervisor's set_effort; kept for its next spawn), None when
    it cannot be applied at all: a runtime with no effort setting, one that cannot switch here, or a
    headless seat whose supervisor does not take set_effort (one started before effort support, until
    it restarts) or is not answering."""
    from scripts import agent_effort as AE
    if not AE.levels(runtime) or desc.get("how") != "live":
        return None
    hl_seat = _headless_seat_for(session)
    if hl_seat and not _headless_effort_control(hl_seat):
        return None
    return "live"


def _headless_effort_control(seat) -> bool:
    """Whether this headless seat's supervisor takes set_effort: its status says effort_control. An
    older supervisor (its status has no such field) or one not answering reads as no."""
    import headless_switch
    try:
        st = headless_switch.request(seat, {"cmd": "status"}, timeout=3.0)
    except Exception:  # noqa: BLE001 — SupervisorDown, a timeout: no control shown, nothing sent
        return False
    return isinstance(st, dict) and st.get("effort_control") is True


def _effort_view(session, root, runtime, desc):
    """GET /agent-model's effort fields: the level kept for this agent (None: the CLI's default), the
    runtime's levels, and whether a pick applies (_effort_how)."""
    from scripts import agent_effort as AE
    return {"effort": AE.get(AE.store_path(ORCH_DIR), AE.root_of(root or session)),
            "effort_levels": AE.levels(runtime), "effort_how": _effort_how(session, runtime, desc)}


def _effort_now(session, meta, runtime, root):
    """The level this agent's session is on, when the session itself says so: a Codex rollout's
    latest turn. None otherwise (Claude): the kept level is not proof of the session's (a reapply
    may have failed), and typing /effort again is cheap, so a re-pick is always applied."""
    if (runtime or "").lower() == "codex":
        from scripts import agent_model_codex as AMC
        roll = _seat_codex_rollout(session, meta)
        return AMC.current_effort(roll) if roll else None
    return None


def _effort_refusal(session, runtime, desc, effort):
    """Why `effort` cannot be applied to this agent, or None."""
    from scripts import agent_effort as AE
    rt = (runtime or "").lower()
    if not AE.levels(rt):
        return "this agent's runtime has no effort setting"
    if not AE.valid(rt, effort):
        return f"{rt} has no effort level {effort!r}"
    if _effort_how(session, runtime, desc) is None:
        return ("a headless seat cannot change its effort until its supervisor restarts (or while it is not "
                "running)" if desc.get("how") == "live"
                else next(iter(desc.get("unavailable", {}).values()), None) or "this agent cannot switch now")
    return None


#: Bounded waits for the per-agent switch lock (codex R13 on #475): a PUT waits for a switch in
#: progress, then answers 503 with nothing changed; a deferred pass skips that agent until its next
#: pass (the pick stays in the file). No executor thread ever waits on the lock without a bound, so
#: a shutdown that joins its threads never hangs on another process's switch.
MODEL_SWITCH_PUT_LOCK_WAIT_S = 20.0
MODEL_SWITCH_PASS_LOCK_WAIT_S = 2.0


def _model_switch_lock(session, timeout):
    """ONE lock per tmux session for every model-switch decision: a PUT (cancel, defer, switch) and
    the deferred applier's whole apply, across threads and gateway processes. A cancel or a newer
    pick therefore either lands before the applier reads the pick, or after the switch it was
    racing finished; never in between (codex R1, R12 on #475). The wait is bounded: past `timeout`
    AMP.LockBusy is raised and nothing ran (R13)."""
    from scripts import agent_model_pending as AMP
    return AMP.session_lock(AMP.state_path(ORCH_DIR), session, timeout=timeout)


def _put_model(session, model, catalog, by, effort=None, revalidate=None, person=True):
    """PUT /agent-model's decision, under the session's switch lock, on a fresh read of the seat
    (an apply that finished while this waited has changed its model). (status, body). `effort`: a
    level already checked against the runtime (_effort_refusal); a level the agent already has is
    no change. `revalidate(root, current, waiting)`: a caller's own condition, re-checked here on the
    fresh read; a (status, body) it returns is the answer and nothing is switched. `person`: a
    person's switch (not limit-watch's automatic drop), which also moves the seat's model pin."""
    from scripts import agent_effort as AE
    from scripts import agent_model as AM
    from scripts import agent_model_pending as AMP
    pend_file = AMP.state_path(ORCH_DIR)
    asked_effort = effort
    with _model_switch_lock(session, MODEL_SWITCH_PUT_LOCK_WAIT_S):
        applied = _settle_applied_unrecorded(pend_file, session)
        root, meta, runtime, current = _seat_for_session(session)
        if applied and applied[1] and applied[1] == set(_seat_session_ids(session, meta)):
            # Still the agent that switch was typed into (a rotation since then is a new agent on
            # its own model): it is on that model even if its seat did not keep the switch.
            current = applied[0]
        desc = AM.describe(runtime, current, catalog, AM.off_runtimes())
        if model not in desc["allowed"]:
            return 422, {"ok": False, "error": desc["unavailable"].get(model) or "not offered for this agent"}
        waiting = AMP.get(pend_file, session)
        if revalidate is not None:
            refused = revalidate(root, current, waiting)
            if refused is not None:
                return refused
        if waiting:
            # A pick never drops the other half of one still waiting: a pick of ANOTHER model keeps
            # the waiting effort, and an effort pick sent with the model it is on keeps the waiting
            # model. The model it is on with no effort stays the explicit cancel of everything waiting.
            if effort is not None:
                if model == current and waiting.get("model") not in (None, current):
                    model = waiting["model"]
            elif model != current:
                effort = waiting.get("effort")
            if model not in desc["allowed"]:
                return 422, {"ok": False, "error": desc["unavailable"].get(model) or "not offered for this agent"}
        if effort is not None and model == current and effort == _effort_now(session, meta, runtime, root):
            effort = None                  # the level it is on already: nothing to type
        if model == current and effort is None:
            # Picking the model it is already on cancels a switch still waiting for the turn to end.
            dropped = AMP.cancel(pend_file, session)
            body = {"ok": True, "model": model, "changed": False,
                    "switching": "switched" if desc["how"] == "live" else "next_rotation"}
            # Picking the model it is on again also repairs a pin left on another model (one a switch
            # before pins followed never moved): the pick says which model the person wants kept. Not when
            # the pick is really a cancel of a waiting switch or an effort pick, and not while the seat sits
            # on limit-watch's drop (its pin keeps the model limit-watch will switch it back to).
            last = AMP.last(pend_file, session) or {}
            repair = (person and not dropped and asked_effort is None
                      and not _by_limit_watch(last.get("by") if isinstance(last, dict) else None))
            pin_warning = _pin_follow(root or session, model, switched=False) if repair else None
            if pin_warning:
                body["pin_warning"] = pin_warning
            if dropped:
                log.info(f"AGENT-MODEL {session} pending -> {dropped.get('model')} CANCELLED by {by}")
                body.update(pending=None, cancelled=True)
            return 200, body
        sids = _seat_session_ids(session, meta) if desc["how"] == "live" else []
        if desc["how"] == "live":
            # A busy agent's switch is DEFERRED, never typed into its turn: recorded, then applied
            # the moment it is idle (_apply_pending_model_switches). The detector's state decides
            # first; the idle-only send's own screen check catches a turn the detector has not seen.
            # Deferred only when this session's identity is known: the applier must be able to
            # tell that it is still the same agent (a rotation reuses the tmux name).
            st = (_agent_status().get_agent_status(session) or {}).get("state")
            if st in MID_TURN_STATES | STALLED_STATES and sids:
                return 202, _defer_model_switch(session, model, current, sids, by, effort)
        # A newer pick replaces an older one still waiting (as a deferred pick does), dropped BEFORE
        # the switch: a record that cannot be written now (LockBusy) is then a 503 with nothing
        # typed, never a switch whose older pick survives to undo it later (codex R14 on #475).
        dropped = AMP.cancel(pend_file, session) if AMP.get(pend_file, session) else None
        if dropped:
            log.info(f"AGENT-MODEL {session} pending -> {dropped.get('model')} REPLACED by {model} ({by})")
        status, body = _switch_model_now(session, model, root, meta, runtime, current, catalog, desc, by,
                                         effort=effort, person=person)
        if model != current and ((status == 200 and body.get("ok")) or body.get("model_switched")):
            # the model switched (a 409 with model_switched = it did, only a following effort waits): record who
            try:
                AMP.note_switched(pend_file, session, model, by)
            except Exception as e:  # noqa: BLE001 — the switch happened; only its record of who made it is missing
                log.warning(f"agent-model: last-switch record failed for {session}: {e!r}")
        if (desc["how"] == "live" and status == 409 and sids
                and body.get("state") in MID_TURN_STATES | STALLED_STATES):
            if body.get("model_switched"):
                # The model switched and a turn began before the effort: the effort waits, and the
                # agent is on the NEW model now.
                return 202, _defer_model_switch(session, model, model, sids, by, body.get("effort") or effort)
            return 202, _defer_model_switch(session, model, current, sids, by, effort)
        return status, body


def _defer_model_switch(session, model, current, sids, by, effort=None):
    """Record a busy agent's switch, effort included (a newer pick replaces an older one); the 202
    body. Called under the session's switch lock."""
    from scripts import agent_model_pending as AMP
    f = AMP.state_path(ORCH_DIR)
    old = AMP.get(f, session)
    if old:
        log.info(f"AGENT-MODEL {session} pending -> {old.get('model')} REPLACED by {model} ({by})")
    entry = AMP.put(f, session, model, current=current, sids=sids, by=by, effort=effort)
    log.info(f"AGENT-MODEL {session} {current} -> {model}{f' effort {effort}' if effort else ''} PENDING (busy) by {by}")
    return {"ok": True, "status": "pending", "applies": "at turn end", "model": model,
            "current": current, "pending_since": entry["since"], **({"effort": effort} if effort else {})}


def _headless_switch_model(seat, model):
    """(status, body) for a headless seat's live switch. 409 with the seat's state when it is
    mid-turn (the caller defers it to the turn's end, as for a pane)."""
    import headless_switch
    try:
        out = headless_switch.request(seat, {"cmd": "set_model", "model": model}, timeout=30.0)
    except headless_switch.SupervisorDown as e:
        return 503, {"ok": False, "error": "headless supervisor not running", "detail": str(e)}
    if out.get("ok"):
        return 200, {"ok": True, "switching": "switched", "headless": True, "how": out.get("how")}
    if out.get("reason") == "busy":
        return 409, {"ok": False, "error": "busy",
                     "state": {"working": "working", "waiting": "waiting_permission"}.get(
                         out.get("state"), out.get("state"))}
    return 502, {"ok": False, "error": out.get("reason") or "refused"}


def _headless_set_effort(seat, effort):
    """(status, body) for a headless seat's effort, through its supervisor (seat_supervisor.py
    set_effort: the CLI's apply_flag_settings, read back; a restart on --effort when the CLI refuses).
    `effort` was checked against the runtime's levels; the supervisor checks it again. 409 with the
    seat's state when it is mid-turn (the caller defers it to the turn's end, as for a pane)."""
    import headless_switch
    try:
        out = headless_switch.request(seat, {"cmd": "set_effort", "effort": effort}, timeout=30.0)
    except headless_switch.SupervisorDown as e:
        return 503, {"ok": False, "error": "headless supervisor not running", "detail": str(e)}
    if out.get("ok"):
        how = out.get("how")
        return 200, {"ok": True, "effort": effort, "headless": True, "how": how,
                     "switching": "next_start" if how == "next-start" else "switched"}
    if out.get("reason") == "busy":
        return 409, {"ok": False, "error": "busy",
                     "state": {"working": "working", "waiting": "waiting_permission"}.get(
                         out.get("state"), out.get("state"))}
    if out.get("reason") == "another level":
        return 502, {"ok": False, "error": f"the agent is on {out.get('now')} effort, not {effort}",
                     "detail": out.get("now")}
    return 502, {"ok": False, "error": out.get("reason") or "refused"}


def _switch_model_now(session, model, root, meta, runtime, current, catalog, desc, by, effort=None, person=True):
    """Switch now: Claude and Codex live (typed only into an IDLE pane), every other runtime at its
    next rotation; then the seat's stored model. (status, body). Blocking: run in an executor.

    `effort` (a level, already checked by _effort_refusal; None leaves the effort alone): Codex picks
    it in the same picker pass; Claude gets `/effort <level>` after any model switch. A model equal
    to `current` with an effort is an effort-only switch. The level is kept for the agent
    (scripts/agent_effort.py) once it applied, so its next spawn passes it too. `person`: a person's
    switch, which also moves the seat's model pin (_follow_model_pin); limit-watch's drop does not."""
    from scripts import agent_effort as AE
    from scripts import agent_model as AM
    model_changes = model != current
    hl_seat = _headless_seat_for(session) if desc["how"] == "live" else None
    capture = lambda: _tmux("capture-pane", "-p", "-t", _st(session)).stdout  # noqa: E731
    send = lambda text: verified_inject(session, text, False, idle_only=True)  # noqa: E731
    eff_result = None
    if hl_seat:
        # A headless seat switches through its supervisor (the CLI's set_model control request, or a
        # restart on --model): nothing is typed, and the host's settings file is never touched. Its
        # effort likewise (set_effort), after the model; a model-only pick sends none: the supervisor's
        # level is a session flag the CLI keeps across set_model, and every restart passes --effort.
        if model_changes:
            status, body = _headless_switch_model(hl_seat, model)
            if status != 200:
                return status, {**body, "model": model, "current": current}
        else:
            body = {"ok": True, "model": model, "switching": "switched", "headless": True}
        if effort:
            est, ebody = _headless_set_effort(hl_seat, effort)
            eff_result = (est, effort if est == 200 else ebody)
            if est == 200:
                body.update(effort=effort, effort_switching=ebody["switching"])
            elif not model_changes:
                return est, {**ebody, "model": model, "current": current, "effort": effort}
    elif desc["how"] == "live" and (runtime or "").lower() == "codex":
        from scripts import agent_model_codex as AMC

        def _keys(k):
            if k == "Escape":
                _tmux("send-keys", "-t", _st(session), "Escape")
            else:
                _tmux("send-keys", "-t", _st(session), "-l", str(k))
        status, body = AMC.switch_live(
            model=model, effort=effort, config_path=AMC.codex_home() / "config.toml",
            lock_path=AM.claude_settings_path(),
            send=send, keys=_keys, capture=capture,
            rollout=_seat_codex_rollout(session, meta))
        if status != 200:
            return status, {**body, "model": model, "current": current}
        if effort:
            body.update(effort=effort, effort_switching="switched")
            eff_result = (200, effort)
    elif desc["how"] == "live":
        reapply = False
        if model_changes and effort is None:
            # Claude keeps a level per model (modelSettings.<model>.effortLevel): after /model the
            # session may be on another level than the one kept for this agent, so it is set again.
            effort = AE.get(AE.store_path(ORCH_DIR), AE.root_of(root or session))
            reapply = effort is not None
        if model_changes:
            title = next((r["title"] for r in catalog if r["id"] == model), None)
            try:
                status, body = AM.switch_live(
                    model=model, settings_path=AM.claude_settings_path(),
                    title=title,
                    # Claude asks to confirm a switch on a seat with history; the switch answers it. The marker,
                    # written right before /model is typed, tells the detector that dialog is ours, not a question
                    # for a person (agent-status.py _gateway_switching). It names the model: only a dialog offering
                    # that model is covered.
                    capture=capture,
                    keys=lambda k: _tmux("send-keys", "-t", _st(session), "-l", str(k)),
                    send=send, find_jsonl=lambda: _seat_transcript_path(session, meta),
                    on_typing=lambda: AM.write_switching_marker(ORCH_DIR, session, model=model, title=title))
            finally:
                try:
                    AM.clear_switching_marker(ORCH_DIR, session)
                except Exception:  # noqa: BLE001 — a stale marker expires on its own (SWITCHING_MARKER_MAX_S)
                    pass
            if status != 200:
                # Name the models, so a client's words say which one the agent is on.
                return status, {**body, "model": model, "current": current}
        else:
            body = {"ok": True, "model": model, "switching": "switched"}
        if effort:
            # After the model: Claude keeps a level per model, so it is set on the model now in use.
            est, ebody = AE.switch_effort_live(
                effort=effort, settings_path=AM.claude_settings_path(), capture=capture,
                keys=lambda k: _tmux("send-keys", "-t", _st(session), "-l", str(k)),
                send=send, find_jsonl=lambda: _seat_transcript_path(session, meta))
            eff_result = (est, effort if est == 200 else ebody)
            if est == 200:
                body.update(effort=effort, effort_switching="switched")
            elif reapply:
                # Not asked for: the model switch stands, and the response says the level did not.
                # A turn that began (409) is no different: nothing is left waiting that a later pass
                # would close as switched without typing; picking the level again sets it.
                eff_result = None
                body["effort_not_set"] = effort
                body["effort_warning"] = (f"switched, but the agent's {effort} effort could not be set again "
                                          f"on the new model: {ebody.get('error') or est}")
            elif not model_changes:
                return est, {**ebody, "model": model, "current": current, "effort": effort}
    else:
        body = {"ok": True, "model": model, "switching": "next_rotation"}

    if eff_result and eff_result[0] == 200:
        try:
            AE.put(AE.store_path(ORCH_DIR), AE.root_of(root or session), effort)
        except Exception as e:  # noqa: BLE001 — it applied; only the next spawn would miss it
            log.error(f"agent-model: effort store write failed for {root}: {e!r}")
            body["effort_warning"] = "set now, but not kept: the agent's next spawn starts on its old effort"
        log.info(f"AGENT-MODEL {session} ({root}) effort -> {effort} by {by}")
    if not model_changes:
        return 200, body

    # The seat's stored model: what its next spawn passes as --model, and what rotation
    # thresholds read. For a next-rotation switch it IS the switch, so a failed write is an
    # error. A live switch already happened and cannot be safely undone: the response says the
    # seat did not keep it, and the next spawn would come back on the old model.
    try:
        from identity_store import identity_writer
        stored = bool(identity_writer.update_session(str(ORCH_DIR), root, {"model": model}))
    except Exception as e:  # noqa: BLE001
        log.error(f"agent-model: registry write failed for {root}: {e!r}")
        stored = False
    # An install that pins seats (state/model_pins.json, which its spawn paths obey over the stored model):
    # a person's pick moves the seat's pin with it, or the next rotation brings the pinned model back over
    # the switch. limit-watch's automatic drop leaves the pin alone (it switches the seat back later).
    pin_warning = _pin_follow(root or session, model) if stored and person else None
    log.info(f"AGENT-MODEL {session} ({root}) {current} -> {model} {body.get('switching')} by {by} stored={stored}")
    body["stored"] = stored
    if pin_warning:
        body["pin_warning"] = pin_warning
    if stored:
        followed = _follow_green_panes(root, model, by)
        if followed:
            body["greens_following"] = followed
    if not stored:
        if body.get("switching") != "switched":
            return 502, {"ok": False, "error": "not stored", "model": model, "current": current,
                         "detail": "the seat's model could not be written; nothing changed"}
        body["warning"] = ("switched now, but the seat did not keep the new model: its next "
                           "spawn will start on the old one")
    if eff_result and eff_result[0] != 200:
        # The model switched (and is kept); the effort did not. Said as the failure it is.
        return eff_result[0], {**eff_result[1], "ok": False, "model": model, "current": model,
                               "effort": effort, "model_switched": True, "stored": stored}
    return 200, body


MODEL_PIN_ALIAS = re.compile(r"(?:-(?:g|gen)\d+)+$")   # a green alias pins as its root (dev-g19-gen1 -> dev)


def _model_pins_path():
    return Path(os.environ.get("MODEL_PINS_FILE") or (ORCH_DIR / "state" / "model_pins.json"))


def _follow_model_pin(root, model):
    """If `root` has a pin in state/model_pins.json ({"<seat root>": "<model>"}), set it to `model`. True when
    written; no file, no pin, the same model, or a file the pin reader would ignore (not JSON, not an object) = nothing
    written. Edited IN PLACE (the same inode: the file can be reached by more than one path), under an flock, with ONE
    pwrite of the whole file from offset 0, padded with spaces to the old length when shorter, never truncated: a
    reader that does not lock sees the old JSON or the new one, never a mix. Read back."""
    import fcntl
    key = MODEL_PIN_ALIAS.sub("", root or "")
    path = _model_pins_path()
    if not key or not path.exists():
        return False
    try:
        with open(path, "rb") as fh:          # read-only first: no pin for this seat = nothing to write, whatever
            peek = json.loads(fh.read())      # the file's permissions
    except ValueError:
        return False
    if not isinstance(peek, dict) or key not in peek or peek[key] == model:
        return False
    fd = os.open(path, os.O_RDWR)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        old = b""
        while chunk := os.pread(fd, 65536, len(old)):
            old += chunk
        try:
            data = json.loads(old)
        except ValueError:
            return False                  # the pin reader applies no pins from it either
        if not isinstance(data, dict) or key not in data or data[key] == model:
            return False
        data[key] = model
        new = json.dumps(data, indent=2).encode()
        new += b" " * max(0, len(old) - len(new) - 1) + b"\n"
        n = os.pwrite(fd, new, 0)
        if n != len(new):
            raise OSError(f"short write {n}/{len(new)}: the pin file may be unreadable until it is fixed")
        try:
            os.fsync(fd)
        except OSError as e:                  # written; durability only
            log.warning(f"agent-model: pin fsync failed: {e!r}")
    finally:
        os.close(fd)
    with open(path) as fh:
        if json.load(fh).get(key) != model:
            raise RuntimeError("pin did not read back")
    return True


def _pin_follow(root, model, switched=True):
    """_follow_model_pin for a person's pick: None when the pin follows (or there is none to follow), else the
    warning the response carries. The switch itself stands either way: the stored model was written."""
    try:
        _follow_model_pin(root, model)
        return None
    except Exception as e:  # noqa: BLE001
        log.error(f"agent-model: pin update failed for {root}: {e!r}")
        head = "switched and stored, but" if switched else "this is the agent's model, but"
        return (f"{head} this seat's model pin could not be moved: its next spawn starts on the pinned model "
                f"until the pin is set")


def _follow_green_panes(root, model, by):
    """A green prewarmed before a switch still runs the old model; promoted as it is, the seat comes back on
    it (gm msg_0900e7c2, intentmagic-health-page 12-17). The stored model already reached its slot
    (shims.model_peers); here each live green pane gets the same pick queued, applied by the deferred pass
    the moment it is idle, through the same locked, confirmed path. Returns the sessions queued."""
    from scripts import agent_model_pending as AMP
    try:
        from identity_store import identity_writer
        greens = identity_writer.green_alias_sessions(str(ORCH_DIR), root) if root else []
    except Exception as e:  # noqa: BLE001 — the blue's switch stands; only the green waits for its own
        log.error(f"agent-model: green lookup failed for {root}: {e!r}")
        return []
    live = _tmux_session_names() if greens else set()
    out = []
    for g in greens:
        if g not in live:
            continue
        try:
            # The green's own switch lock (bounded): blue -> green is the only nesting, a green has no greens.
            with _model_switch_lock(g, MODEL_SWITCH_PASS_LOCK_WAIT_S):
                _, gmeta, _, gcurrent = _seat_for_session(g)
                if gcurrent == model:
                    # Already on it. A pick queued for it by an EARLIER blue switch (A->B, then back to A while the
                    # green was busy) would otherwise type B later and put the seat on B at promote (review #946).
                    stale = AMP.get(AMP.state_path(ORCH_DIR), g)
                    if stale and stale.get("model") != model:
                        AMP.cancel(AMP.state_path(ORCH_DIR), g)
                        log.info(f"AGENT-MODEL {g} green of {root}: queued {stale.get('model')} dropped, on {model}")
                    continue
                sids = _seat_session_ids(g, gmeta)
                if not sids:
                    # As for any deferred pick: never queued blind. Its slot already carries the model, so the
                    # successor after it spawns right; this pane is said, not guessed at.
                    log.warning(f"AGENT-MODEL {g} green of {root}: identity unreadable, {model} NOT queued")
                    continue
                AMP.put(AMP.state_path(ORCH_DIR), g, model, current=gcurrent, sids=sids, by=f"{by}:follow-blue")
            out.append(g)
            log.info(f"AGENT-MODEL {g} green of {root}: {gcurrent} -> {model} queued (follows the blue)")
        except Exception as e:  # noqa: BLE001 — LockBusy included: a switch for that green is in progress
            log.error(f"agent-model: could not queue {model} for green {g} of {root}: {e!r}")
    return out


def _report_stale_model_switch(session, entry):
    """A deferred switch has waited past AMP.STALE_AFTER_S with the agent still busy: said once,
    never dropped. (An install with a coordinator agent can override this to tell it.)"""
    log.warning(f"AGENT-MODEL {session}: the switch to {entry.get('model')} asked at "
                f"{entry.get('since')} is still waiting for the agent's turn to end")


def _apply_pending_model_switches(now=None, stop=None):
    """One pass over the deferred switches: each idle agent's is applied through the normal
    locked path; a busy agent's waits (reported once when stale); an agent that is gone, rotated
    to a new session, or whose switch fails, has its pick closed in `last` with the reason, so the
    operator's pick never vanishes without a word. `stop` (a threading.Event the app's shutdown
    sets) ends the pass before its next agent (codex R13 on #475). Returns [(session, outcome)]."""
    import time as _t
    from scripts import agent_model_pending as AMP
    f = AMP.state_path(ORCH_DIR)
    now = _t.time() if now is None else now
    out = []
    for session in list(AMP.pending_sessions(f)):
        if stop is not None and stop.is_set():
            break                      # shutting down: the rest wait in the file for the next start
        try:
            with _model_switch_lock(session, MODEL_SWITCH_PASS_LOCK_WAIT_S):
                r = _apply_pending_one(f, session, now)
        except AMP.LockBusy:
            continue                   # a switch for it is in progress elsewhere: the next pass decides
        except AMP.StateUnreadable as e:
            # One agent's damaged marker never stops the others; its pick waits, typed never.
            log.error(f"agent-model: {session}: {e}")
            continue
        if r:
            out.append((session, r))
    return out


def _settle_applied_unrecorded(f, session):
    """Under the session's switch lock: record "switched" for a pick a gateway already switched
    but could not record (AMP.applied_mark, shared by every gateway process). Returns (model, sids):
    the model that switch put on the agent with that identity, else None. A PUT calls it first and
    takes that model as current only while the session still has EXACTLY that identity (codex R16,
    R17, R20 on #475); LockBusy propagates with the marker kept."""
    from scripts import agent_model_pending as AMP
    m = AMP.applied_mark(f, session)
    if not m:
        return None
    e = AMP.get(f, session)
    if e and e.get("since") == m["since"]:
        AMP.resolve(f, session, m["since"], "switched")
    AMP.clear_applied(f, session)
    return m["model"], set(m["sids"])


#: Detector states with no turn that will end: a deferred pick there is closed, never kept waiting.
_SWITCH_TERMINAL_STATES = {"stopped", "crashed", "offline"}


def _carry_pick_across_promote(f, session, e):
    """A green's pick ('<root>-g<N>') whose pane was promoted while it waited: the promote renames the tmux
    session to <root>. The same agent (EXACTLY the identity recorded) now answers there, so the pick moves to
    that name and the next pass applies it; else the promoted pane would run the old model for a whole
    generation (review on #946). Returns the new name, or None."""
    from scripts import agent_model_pending as AMP
    m = re.match(r"^(?P<base>.+)-g\d+$", session)
    if not m or m["base"] not in _tmux_session_names() or not e.get("sids"):
        return None
    try:
        # Under the ROOT's switch lock too (bounded): a person's switch on the promoted seat holds it while it
        # cancels and types; a carry slipped in between would type the older pick over theirs (review r2).
        # LockBusy propagates: the pass leaves this pick waiting for the next one.
        with _model_switch_lock(m["base"], MODEL_SWITCH_PASS_LOCK_WAIT_S):
            _, meta, _, current = _seat_for_session(m["base"])
            if set(_seat_session_ids(m["base"], meta) or ()) != set(e["sids"]):
                return None
            if AMP.get(f, m["base"]):
                return None            # the seat has a pick of its own: the newer one stands
            AMP.put(f, m["base"], e["model"], current=current, sids=list(e["sids"]), by=e.get("by"),
                    effort=e.get("effort"))
            AMP.cancel(f, session)
    except AMP.LockBusy:
        raise
    except Exception as ex:  # noqa: BLE001 — closed as gone below, said in the log
        log.error(f"agent-model: carrying {session}'s pick to {m['base']} failed: {ex!r}")
        return None
    log.info(f"AGENT-MODEL {session} promoted to {m['base']}: pick {e['model']} carried")
    return m["base"]


def _apply_pending_one(f, session, now):
    """Apply or close one session's pick, under its switch lock (held by the caller). The pick is
    re-read here, so one the operator cancelled or replaced meanwhile is never typed. Returns the
    outcome, or None when it keeps waiting."""
    from scripts import agent_model as AM
    from scripts import agent_model_pending as AMP
    e = AMP.get(f, session)
    if not e:
        return None
    since = e.get("since")

    def close(outcome, reason=None):
        AMP.resolve(f, session, since, outcome, reason=reason, now=now)
        if mark:
            AMP.clear_applied(f, session)
        return outcome if not reason else f"{outcome}: {reason}"

    mark = AMP.applied_mark(f, session)
    if mark and mark["since"] == since:
        return close("switched")       # a gateway already switched it: record it, type nothing

    def wait():
        """It keeps waiting, whatever for (a busy agent, an identity that cannot be read): a pick
        waiting past STALE_AFTER_S is reported once (codex R4 on #475)."""
        if (AMP.view(e, now) or {}).get("stale") and not e.get("reported"):
            _report_stale_model_switch(session, e)
            AMP.mark_reported(f, session, since)
        return None
    if session not in _tmux_session_names():
        carried = _carry_pick_across_promote(f, session, e)
        if carried:
            return f"carried to {carried}"
        return close("failed", "the agent is no longer running")
    st = (_agent_status().get_agent_status(session) or {}).get("state")
    if st in _SWITCH_TERMINAL_STATES:
        # Not a turn that will end: the CLI is gone from the pane. Its next start is a new session
        # on the seat's stored model; the pick is closed with the reason (codex R8 on #475). Before
        # the identity check: closing types nothing, and a gone CLI may leave no identity (R9).
        return close("failed", f"the agent {st} before its turn ended")
    root, meta, runtime, current = _seat_for_session(session)
    sids = _seat_session_ids(session, meta)
    if not sids:
        return wait()                  # cannot tell it is the same agent right now: never apply blind
    if set(e.get("sids") or []) != set(sids):
        # EXACTLY the identity recorded when it was asked: an overlap is not enough (a stale pane
        # event next to a rotated seat's new id would match the old one; codex R2 on #475).
        # Residual, accepted: a rotation that lands between this check and the keystrokes (the
        # rotation engine is another process; no gateway lock can close it) gives the pick to the
        # SAME seat's successor, idle by then: the seat the operator asked about, not another agent.
        return close("failed", "the agent moved to a new session before its turn ended")
    if st not in INJECTABLE_STATES:
        return wait()
    from scripts import agent_effort as AE
    effort = e.get("effort")
    if effort and e.get("model") == current and effort == _effort_now(session, meta, runtime, root):
        effort = None                  # it is on that level already
    if e.get("model") == current and not effort:
        return close("switched")
    orch_root = _orchestra_root()
    catalog = AM.load_catalog((runtime or "").lower(), orch_root / "config" / "providers.json",
                              orch_root / "state")
    desc = AM.describe(runtime, current, catalog, AM.off_runtimes())
    if effort:
        # Checked again now: the seat may have gone headless (or the runtime away) since it was asked.
        why = _effort_refusal(session, runtime, desc, effort)
        if why:
            return close("failed", why)
    if e.get("model") not in desc["allowed"] or desc["how"] != "live":
        return close("failed", desc["unavailable"].get(e.get("model")) or "no longer offered for this agent")
    by = e.get("by") or "deferred"
    status, body = _switch_model_now(session, e["model"], root, meta, runtime, current, catalog,
                                     desc, by, effort=effort,
                                     person=not _by_limit_watch(by) and not str(by).endswith(":follow-blue"))
    if status == 200:
        # Residual, accepted (codex R18 on #475): a gateway that DIES between these keystrokes and
        # the record below (and whose registry write also failed) leaves the pick pending, and the
        # next start types the same /model into the same idle agent again. A marker written BEFORE
        # typing cannot close it: after a crash it cannot say whether the keys went out, and reading
        # it as "switched" would record a switch that never happened. Typing the same model twice is
        # the safe side: idle-only, confirmed by the CLI's own line, same result.
        try:
            return close("switched")
        except AMP.LockBusy:
            AMP.mark_applied(f, session, since, e.get("model"), sids)
            raise
    if status == 409:
        return wait()                  # a turn started first: wait for the next idle moment
    return close("failed", str(body.get("detail") or body.get("error") or f"HTTP {status}"))


async def _pending_model_switch_loop(app):
    """Every 5 s, apply the deferred switches whose agents went idle (off the event loop)."""
    import asyncio
    stop = app[_events_stop_key()]
    loop = asyncio.get_event_loop()
    while not stop.is_set():
        try:
            # The whole pass, the file read included, runs off the event loop (codex R6 on #475).
            await loop.run_in_executor(None, _apply_pending_model_switches, None,
                                       app["_pending_model_switch_stop"])
        except Exception as e:  # noqa: BLE001 — one bad pass never stops the loop
            log.error(f"agent-model: deferred switch pass failed: {e!r}")
        try:
            await asyncio.wait_for(stop.wait(), timeout=5.0)
        except asyncio.TimeoutError:
            pass


async def _start_pending_model_switches(app):
    import asyncio
    app["_pending_model_switch_stop"] = _threading.Event()
    app["_pending_model_switch_task"] = asyncio.ensure_future(_pending_model_switch_loop(app))


async def _stop_pending_model_switches(app):
    """The loop ends when shutdown sets the stop event; cancel it too, so a restart never waits on
    a pass in progress (a pass is resumable: its pick stays in the file until it is closed)."""
    stop = app.get("_pending_model_switch_stop")
    if stop is not None:
        stop.set()                     # a pass in its executor thread stops before its next agent
    task = app.get("_pending_model_switch_task")
    if task is not None and not task.done():
        task.cancel()


# ---------------------------------------------------------------------------
# Attention detector (part 1): once a minute, off the event loop, mirror pending completion cards into
# Updates, record failed transitions (crashed / out of usage / signed out), and run the person's timeout
# rules over what is waiting and who has stalled. Fail-open: an exception is logged (once per class per
# hour) and the tick is skipped. Read-only toward panes: capture-pane only, never a key.
# ---------------------------------------------------------------------------

_ATTN_ERRORS: dict = {}


def _attention_interval_s() -> float:
    import attention_config
    return float(attention_config.load().detector_interval_s)


def _attention_log_once(e):
    import time as _time
    k = type(e).__name__
    if _time.time() - _ATTN_ERRORS.get(k, 0) >= 3600:
        _ATTN_ERRORS[k] = _time.time()
        log.error(f"attention: tick skipped: {e!r}")


def _attention_agents(cfg):
    """(rows, ok): the /agents rows, from the shared cache when it is younger than one tick."""
    import time as _time
    try:
        if _agents_cache.get("data") is None or _time.time() - (_agents_cache.get("at") or 0) > \
                cfg.detector_interval_s:
            _refresh_agents_cache()
        rows = _agents_cache.get("data")
        return (rows, True) if isinstance(rows, list) else ([], False)
    except Exception as e:  # noqa: BLE001 — a failed scan clears nothing (attention_detect.apply_tick)
        _attention_log_once(e)
        return [], False


def _attention_conditions(rows, cfg):
    """Failed conditions from the agents rows, each pane screen and each headless stream; per-source scans."""
    import attention_detect as AD
    conds, scans = list(AD.from_agents(rows, cfg)), {}
    for r in rows:
        agent, sess = r.get("id"), r.get("tmux_session") or r.get("id")
        if not agent or r.get("unregistered") or r.get("state") in ("working", "offline", "crashed"):
            # Only registered agents, and never a screen mid-turn. An unregistered session is not an
            # agent (a provider sign-in session shows a login screen by design).
            continue
        seat = _headless_seat_for(sess) if r.get("headless") else None
        try:
            if seat:
                home = ORCH_DIR / "state" / "headless" / seat
                sid = (_load_json(home / "seat.json") or {}).get("session_id")
                c = AD.from_headless_result(agent, AD.last_headless_result(home / "events.jsonl", sid), cfg)
                scans[f"headless:{agent}"] = "ok"
            else:
                c = AD.from_screen(agent, _strip_ansi(_capture_pane(sess, lines=60)), cfg)
                scans[f"pane:{agent}"] = "ok"
            if c:
                conds.append(c)
        except Exception as e:  # noqa: BLE001 — this source failed: its rows stay as they are
            scans[f"{'headless' if seat else 'pane'}:{agent}"] = "failed"
            _attention_log_once(e)
    return conds, scans


def _attention_tick():
    """One detector pass, then the supervision housekeeping (which runs even with the detector off: the safety
    gate's holds and gate.json do not depend on it). Sync: runs in the executor."""
    try:
        _attention_tick_inner()
    except Exception as e:  # noqa: BLE001 — fail-open: the next tick tries again
        _attention_log_once(e)
    _supervision_tick()


def _attention_tick_inner():
    from datetime import datetime as _dt, timezone as _tz
    import attention_config, attention_detect as AD, attention_items as AI, attention_rules as AR
    import attention_store as AS
    import approval_notify
    cfg = attention_config.load()
    if not attention_config.detector_on(cfg, _data_dir()):
        return
    astore = AttentionStore(); astore.migrate()
    if not astore.armed:
        return
    now = _dt.now(_tz.utc)
    ledger = ApprovalStore(); ledger.migrate()
    qstore = QuestionnaireStore(); qstore.migrate()
    AS.mirror_completions(astore, ledger)
    rows, agents_ok = _attention_agents(cfg)
    # Only registered agents: an unregistered session (a provider sign-in session, a scratch shell) is not
    # an agent, so it never raises a failed / stuck Update or feeds a no-progress rule.
    rows = [r for r in rows if not r.get("unregistered")]
    conds, scans = _attention_conditions(rows, cfg)
    scans["agents"] = "ok" if agents_ok else "failed"
    person, tz = _attention_person()
    try:
        waiting = [AI.from_pending_row(r, AI.Ctx(person=person, tz=tz, now=now)) for r in _pending_rows(None)]
        waiting = [w for w in waiting if w is not None]
        scans["ledger"] = "ok"
    except Exception as e:  # noqa: BLE001
        waiting, scans["ledger"] = [], "failed"
        _attention_log_once(e)
    reg = (_load_json(ORCH_DIR / "registry.json") or {}).get("agents") or {}
    live = {r.get("id") for r in rows if r.get("id")} | set(reg if isinstance(reg, dict) else [])
    AD.apply_tick(astore, conds, now, cfg, live_agents=live, scans=scans, ledger=ledger, qstore=qstore)
    observations = AD.unanswered(waiting) + AD.no_progress(rows, now, AR.STALL_S)
    rs = AR.RuleStore(astore)
    rs.seed_defaults(person)

    def resume(row):
        try:
            approval_resume.fire_resume(row, ledger)
        except Exception as e:  # noqa: BLE001 — the answer is durable; the watchdog retries delivery
            log.error(f"attention: resume after a rule answer failed for {row.get('id')}: {e!r}")
    import notify_policy
    states = {r.get("id"): r.get("state") for r in rows if r.get("id")}
    ctx = AR.EngineCtx(
        person=person, ledger=ledger, qstore=qstore, apply_answer=apply_answer,
        notify_card=lambda rid: approval_notify.notify(rid, store=ledger),
        notify_questionnaire=lambda qid: approval_notify.notify_questionnaire(qid, store=qstore),
        deliver_discarded=approval_resume.deliver_discarded,
        qnr_deliver_discarded=questionnaire_resume.deliver_discarded,
        schedule_resume=resume, is_protected=_session_is_protected,
        registry=lambda: reg if isinstance(reg, dict) else {}, agent_states=lambda: dict(states),
        history=ledger.history, prefs=lambda: notify_policy.load_prefs(ORCH_DIR, person),
        gate=_rules_gate_view(person))
    AR.Engine(rs, astore, ctx).tick(now, observations, agents_ok=agents_ok)


def _rules_gate_view(person):
    """The supervision side of the timeout rules' safety gate (plan §8.2): covered gate cards, held declared
    categories and each agent's gate coverage. Unarmed or unreadable -> the strict view (declared categories are
    held, coverage is 'off'), so a rule refuses rather than acts."""
    import attention_rules as AR
    import gate_config as GC
    import gate_policy as GP
    import time as _time
    strict = AR.GateView(covers=lambda item, raw: False, held=lambda agent, hits: list(hits),
                         status=lambda agent: "off")
    try:
        ss = _sup_store()
        ss.migrate()
        if not ss.armed:
            return strict
        registry = _sup_registry()
        reg = _sup_reg_agents(registry)
        data = _sup_data()
    except Exception as e:  # noqa: BLE001
        _attention_log_once(e)
        return strict
    cached = _agents_cache.get("data")
    cache_rows = {r.get("id"): r for r in cached if isinstance(r, dict)} if isinstance(cached, list) else {}

    def held(agent, hits):
        roles = {r["id"]: r for r in ss.roles(person)}
        project = GP.project_of(agent, registry, data)
        res = GP.resolve(ss.person_rows(person), roles, ss.assignments(person), agent, project)
        return GP.held_hits(hits, resolved=res, grants=ss.grants(person, states=("active",)), agent=agent,
                            project=project)

    def status(agent):
        row = reg.get(agent) if isinstance(reg.get(agent), dict) else reg.get(_sup_base(agent))
        row = row if isinstance(row, dict) else {}
        gate = GC.read_gate(data)
        return _sup_gate_status(agent, _sup_runtime(agent, row, cache_rows), gate.get("mode", "off"),
                                GC.kill_switch(data), GC.seen(data), row, _time.time())["status"]

    return AR.GateView(
        covers=lambda item, raw: GP.covers_item(item, raw, ss, person=person, registry=registry, data_dir=data),
        held=held, status=status)


_ATTN_STOP_KEY = None
_ATTN_TASK_KEY = None


def _attn_keys():
    global _ATTN_STOP_KEY, _ATTN_TASK_KEY
    if _ATTN_STOP_KEY is None:
        import asyncio
        from aiohttp import web
        _ATTN_STOP_KEY = web.AppKey("attention_stop", asyncio.Event)
        _ATTN_TASK_KEY = web.AppKey("attention_task", asyncio.Task)
    return _ATTN_STOP_KEY, _ATTN_TASK_KEY


async def _attention_loop(app):
    import asyncio
    stop_key, _ = _attn_keys()
    stop = app[stop_key]
    loop = asyncio.get_event_loop()

    async def until_stop(aw):
        """`aw`, unless shutdown starts first (the handle_events shape): a tick still in the executor
        finishes in the background, which is safe because each of its writes is one transaction."""
        task = asyncio.ensure_future(aw)
        waiter = asyncio.ensure_future(stop.wait())
        try:
            await asyncio.wait({task, waiter}, return_when=asyncio.FIRST_COMPLETED)
            if task.done():
                return task.result()
            raise _EventsStopped()
        finally:
            for f in (task, waiter):
                if not f.done():
                    f.cancel()
            await asyncio.gather(task, waiter, return_exceptions=True)
    try:
        while not stop.is_set():
            # Wait first: a (re)starting gateway is not loaded with a fleet scan in its first minute.
            await until_stop(asyncio.sleep(_attention_interval_s()))
            try:
                await until_stop(loop.run_in_executor(None, _attention_tick))
            except _EventsStopped:
                raise
            except Exception as e:  # noqa: BLE001
                _attention_log_once(e)
    except (_EventsStopped, asyncio.CancelledError):
        pass


async def _start_attention_detector(app):
    import asyncio
    stop_key, task_key = _attn_keys()
    app[stop_key] = asyncio.Event()
    app[task_key] = asyncio.ensure_future(_attention_loop(app))


async def _attention_on_shutdown(app):
    stop_key, _ = _attn_keys()
    stop = app.get(stop_key)
    if stop is not None:
        stop.set()


async def _stop_attention_detector(app):
    import asyncio
    stop_key, task_key = _attn_keys()
    if app.get(stop_key) is not None:
        app[stop_key].set()
    task = app.get(task_key)
    if task is None or task.done():
        return
    try:
        await asyncio.wait_for(asyncio.shield(task), 5)
    except (asyncio.TimeoutError, asyncio.CancelledError):
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def handle_agent_menu_capture(request):
    """POST /agent-menu-capture {session} -> the full multi-part menu payload.

    Runs the ACTIVE capture walk (DEC-1786866488 §A): presses Right to page a
    multi-part AskUserQuestion and returns parts[] + walk_complete. This is the
    SEPARATE explicit entrypoint (the passive detector never presses keys); the
    client calls it once to hydrate a multi-part surface. Read-only w.r.t. the
    agent's ANSWER (Right is navigation-only, never Enter/digit)."""
    if not _authorized(request):
        return _json({"ok": False, "error": "unauthorized"}, status=401)
    try:
        data = await request.json()
    except Exception:
        return _json({"ok": False, "error": "bad json"}, status=400)
    session = str(data.get("session", "")).strip()
    if not session:
        return _json({"ok": False, "error": "session required"}, status=400)
    refusal = _protected_refusal(request, session)
    if refusal is not None:
        return _json(refusal, status=403)
    if session not in _tmux_session_names():
        return _json({"ok": False, "error": "no such session"}, status=404)
    import asyncio
    # §1.1(b) condition 4 — LEDGER CACHE READ: if a pending menu row for this
    # session is already fully hydrated (walk_complete:true), serve it WITHOUT
    # actuating the live pane. Solves in-flight coalescing: once the first walk
    # wrote back, every later request (any surface) reads the stored payload.
    store = ApprovalStore(); store.migrate()
    # The menu on screen now (the detector's read: no key pressed) names the one card a stored or fresh walk belongs
    # to (menu_read_bridge): a walk of a menu that has since changed is neither served nor written back.
    import menu_read_bridge as _mrb
    _st = await asyncio.get_event_loop().run_in_executor(None, lambda: _agent_status().get_agent_status(session))
    capture = _st.get("pending_menu") if isinstance(_st, dict) else None
    menu_key = _mrb.op_key_for(session, capture)
    cached = await asyncio.get_event_loop().run_in_executor(
        None, lambda: store.cached_hydration(session, op_key=menu_key)) if menu_key else None
    if isinstance(cached, dict):
        return _json({"ok": True, "session": session, "cached": True,
                      "parts": cached.get("parts") or [],
                      "part_count": cached.get("part_count", len(cached.get("parts") or [])),
                      "walk_complete": True})
    out = await asyncio.get_event_loop().run_in_executor(
        None, lambda: menu_capture_walk(session))
    # §1.1(b) condition 1 — LEDGER WRITE-BACK, STRICTLY gated on walk_complete:true.
    # A successful walk hydrates the pending row (full parts[] + walk_complete,
    # clears needs_hydration) so a later part-2 answer validates (AGY-caught 400)
    # and the ledger becomes the cache. An aborted/partial walk writes NOTHING.
    if isinstance(out, dict) and out.get("walk_complete") and out.get("parts"):
        if menu_key and _mrb.walk_is_of(capture, out):
            # No card yet for this multi-part menu (the bridge's tick has not run, or skipped it as incomplete): make
            # it now from this walk, so it is born with every part's question. Then write the walk onto this menu's
            # card, whichever made it (a card the tick stored marked needs_hydration is completed here).
            try:
                rid, why = await asyncio.get_event_loop().run_in_executor(
                    None, lambda: _mrb.bridge_on_read(store, session, capture, out, _st.get("state")))
                if rid:
                    print(f"[watch_gateway] menu card on read ({session}): {rid} {why}", file=sys.stderr)
            except Exception as e:  # noqa: BLE001 — never 500 the walk; the next tick still bridges it
                print(f"[watch_gateway] menu card on read failed ({session}): {e}", file=sys.stderr)
            try:
                await asyncio.get_event_loop().run_in_executor(
                    None, lambda: store.hydrate_menu(session, out, op_key=menu_key))
            except Exception as e:  # noqa: BLE001 — write-back best-effort, never 500 the walk
                print(f"[watch_gateway] hydrate_menu write-back failed ({session}): {e}",
                      file=sys.stderr)
        else:
            print(f"[watch_gateway] walk not written back ({session}): the menu on screen is not the one walked",
                  file=sys.stderr)
    # The walk's instance (DEC-1791405753559307 phase 0), in the RESPONSE only, never in `out`:
    # hydrate_menu persists the walk onto the session's pending rows, and an id there would be a
    # claim about rows that are not this menu.
    resp = {"ok": True, "session": session, **out}
    if isinstance(out, dict) and (out.get("parts") or out.get("question")):
        _inst = await asyncio.get_event_loop().run_in_executor(None, _menu_hook_instance, session, out)
        if _inst:
            resp["instance"] = _inst
        # The chat's multi-part pager gets the agent's own words too (a deep copy: `out` was written to the store
        # as walked, and the batch replays by option number, never by label).
        sm = await asyncio.get_event_loop().run_in_executor(None, _structured_menu, session, resp)
        if sm is not None:
            resp = sm
    return _json(resp)


async def handle_agent_screen(request):
    """GET /agent-screen?session=&lines= -> ANSI-stripped pane tail + live state.
    The chat surface's honest 'reply view': what the agent's screen shows now."""
    if not _authorized(request):
        return _json({"ok": False, "error": "unauthorized"}, status=401)
    session = request.query.get("session", "").strip()
    if not session:
        return _json({"ok": False, "error": "session required"}, status=400)
    if session not in _tmux_session_names():
        return _json({"ok": False, "error": "no such session"}, status=404)
    try:
        lines = max(10, min(200, int(request.query.get("lines", 60))))
    except (TypeError, ValueError):
        lines = 60
    import asyncio
    loop = asyncio.get_event_loop()
    pane = await loop.run_in_executor(None, _capture_pane, session, lines)
    st = await loop.run_in_executor(None, _agent_status().get_agent_status, session)
    out = {"ok": True, "session": session,
           "screen": _strip_ansi(pane or ""),
           "state": _STATE_MAP.get(st.get("state"), st.get("state")),
           "activity": st.get("activity") or "",
           "context_pct": st.get("context_pct") or "",
           "context_pct_of_window": _int_or_none(st.get("context_pct_of_window")),
           "context_pct_of_budget": _int_or_none(st.get("context_pct_of_budget")),
           # which CLI runs the seat, exactly as /agents sends it (the screen colours by it).
           "provider": _str_or_none((st.get("process") or {}).get("runtime")),
           # Rich live-turn detail (spinner line telemetry) for the
           # app's status strip: "Catapulting · 2m 36s · ↑766 tokens".
           "elapsed": st.get("elapsed") or "",
           "tokens": st.get("tokens") or "",
           "tool": st.get("tool") or ""}
    # §2: pass pending_menu when the detector emits it (additive/nullable),
    # stamped with §1a input_kind so the chat card can render free_text/chat
    # affordances (the operator live-finding 07:27: un-stamped "Type something." armed
    # as direct → stray digits typed into the TUI field).
    if isinstance(st, dict) and st.get("pending_menu"):
        pm = stamp_input_kinds(dict(st["pending_menu"]))
        if _terminal_only(pm):
            pm["answer_in_terminal"] = True             # every surface says so; /agent-key refuses it
            pm["answer_in_terminal_reason"] = _terminal_only_reason(pm)
        # Per-instance identity (DEC-1786771513): stamp instance_id on a PERMISSION
        # menu so the iOS chat card can .id(instance_id) and reset its @State
        # armed/selected when a new same-question prompt replaces an answered one
        # (the operator's pre-armed-option-2 symptom). Additive, permission-only; other
        # menu kinds are unaffected.
        _inst = await loop.run_in_executor(None, _menu_hook_instance, session, st["pending_menu"])
        if _inst:
            pm["instance"] = _inst          # the CLI tool_use_id (DEC-1791405753559307 phase 0)
        if pm.get("kind") == "permission":
            _n, _digest = _stamp_instance(session, pm)
            pm["instance_id"] = f"{_digest}:{_n}"     # shipped meaning; the hook id is `instance`
            # the LEDGER instance: the tap check compares against digest:n, never the hook id
            _note_served(request, session, f"{_digest}:{_n}")
        else:
            _note_served(request, session, _SERVED_OTHER)
        _key = _menu_card_key(session, st["pending_menu"])
        if _key:
            pm["op_key"] = _key             # the same op_key as this menu's card row (/api/approvals/unified)
        # The agent's own words on the chat card (full question, clean labels, details, previews, Recommended,
        # notes), as on its Approvals card. op_key and the instance ledger keep the pane's text; no match = the scrape.
        sm = await loop.run_in_executor(None, _structured_menu, session, pm)
        if sm is not None:
            pm = sm
        out["pending_menu"] = pm
    elif isinstance(st, dict):
        await loop.run_in_executor(None, _menu_hook_instance, session, None)   # no menu: reset the memo
    # Ghost-suggestion chip (spec 2026-08-15 §3a.2): surface the CLI-suggested
    # ghost as additive nullable `suggested_prompt`. get_agent_status only emits
    # composer_ghost when the FINAL state is idle AND zero typed text (fail-closed,
    # F2) -> a mid-turn or typed-composer screen yields no chip. Untruncated value
    # (F6): the client truncates for display only; /agent-suggest compares full.
    if isinstance(st, dict) and st.get("composer_ghost"):
        out["suggested_prompt"] = st["composer_ghost"]
    return _json(out)


# API_URL is defined with the People passthrough above (one definition, one source).

# ---------------------------------------------------------------------------
# P3: /upload — bearer-gated streaming proxy to the API's /api/uploads
# (SPEC_ios-attach §B). The API's multer route stays the single owner of
# storage/filenames/allowlist; the gateway adds the funnel-grade wrapper:
# auth, 25MB cap, magic-byte sniff, rate limit. Write-only (no read-back).
# ---------------------------------------------------------------------------

# 100MB (was 25): the operator 2026-08-10 — video glitch recordings ride /upload to any
# agent (a 6s capture is ~8MB; ~1min fits under 100MB). Matches the API multer cap.
UPLOAD_MAX_BYTES = int(os.environ.get("WATCH_GATEWAY_UPLOAD_MAX", str(100 * 1024 * 1024)))
UPLOAD_RATE_N, UPLOAD_RATE_WINDOW_S = 20, 300          # 20 uploads / 5 min
_upload_times: list = []

# Executable magic bytes / shebang — rejected regardless of extension (§B.2.3).
_EXEC_MAGICS = (b"\x7fELF", b"MZ", b"\xfe\xed\xfa\xce", b"\xfe\xed\xfa\xcf",
                b"\xce\xfa\xed\xfe", b"\xcf\xfa\xed\xfe", b"#!")


def _upload_rate_ok() -> bool:
    import time as _time
    now = _time.time()
    _upload_times[:] = [t for t in _upload_times if now - t < UPLOAD_RATE_WINDOW_S]
    if len(_upload_times) >= UPLOAD_RATE_N:
        return False
    _upload_times.append(now)
    return True


async def handle_upload(request):
    if not _authorized(request):
        return _json({"ok": False, "error": "unauthorized"}, status=401)
    if not _upload_rate_ok():
        return _json({"ok": False, "error": "rate limited"}, status=429)

    import aiohttp
    try:
        reader = await request.multipart()
    except Exception:
        return _json({"ok": False, "error": "multipart body required"}, status=400)

    field = await reader.next()
    while field is not None and field.name != "file":
        field = await reader.next()
    if field is None:
        return _json({"ok": False, "error": "field 'file' required"}, status=400)

    filename = field.filename or "upload.bin"
    # Stream chunks, enforcing the cap + sniffing the head as we go.
    chunks, total, head = [], 0, b""
    while True:
        chunk = await field.read_chunk(256 * 1024)
        if not chunk:
            break
        total += len(chunk)
        if total > UPLOAD_MAX_BYTES:
            return _json({"ok": False, "error": f"file exceeds {UPLOAD_MAX_BYTES // (1024*1024)}MB cap"},
                         status=413)
        if len(head) < 4096:
            head += chunk[: 4096 - len(head)]
        chunks.append(chunk)
    if total == 0:
        return _json({"ok": False, "error": "empty file"}, status=400)
    if any(head.startswith(m) for m in _EXEC_MAGICS):
        return _json({"ok": False, "error": "executable content rejected"}, status=400)

    data = aiohttp.FormData()
    data.add_field("file", b"".join(chunks), filename=filename,
                   content_type=field.headers.get("Content-Type", "application/octet-stream"))
    try:
        async with aiohttp.ClientSession() as s:
            async with s.post(f"{API_URL}/api/uploads", data=data,
                              timeout=aiohttp.ClientTimeout(total=60)) as r:
                body = await r.json(content_type=None)
                if r.status == 200:
                    body["ok"] = True
                    body["size"] = body.get("size", total)
                return _json(body, status=r.status)
    except Exception as e:  # noqa: BLE001
        return _json({"ok": False, "error": f"api unreachable: {e}"}, status=502)


# --- Wake a parked seat on chat open (#895 follow-up for the apps) ------------------------------
# The apps reach only this gateway. The API's POST /api/agents/:id/wake answers at once when the seat is
# not parked, and otherwise holds the request until the seat is up (~15-25 s, up to 150 s). A Funnel hop
# must not hold that long, so the gateway answers within AGENT_WAKE_FIRST_WAIT_S: the API's own answer
# when it has one, else 202 {"action":"waking"} while the wake goes on here. The app polls the same POST:
# one wake per seat at a time; a finished result is handed to the next poll (kept AGENT_WAKE_KEEP_S).
AGENT_WAKE_FIRST_WAIT_S = 8.0
AGENT_WAKE_KEEP_S = 120.0
_AGENT_WAKE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}\Z")
_agent_wakes: dict = {}


async def _agent_wake_api(agent: str):
    """Loopback hop to the API; returns (status, json). Patched in tests."""
    import aiohttp   # module-local, like every other aiohttp user in this file
    async with aiohttp.ClientSession() as s:
        async with s.post(f"{API_URL}/api/agents/{agent}/wake",
                          timeout=aiohttp.ClientTimeout(total=170)) as r:
            return r.status, await r.json(content_type=None)


def _agent_wake_result(task):
    try:
        return task.result()
    except Exception as e:  # noqa: BLE001 — surface cleanly to the app
        return 502, {"ok": False, "action": "failed", "error": f"api unreachable: {e}"}


async def handle_agent_wake(request):
    """POST /agent-wake {agent} -> the API's wake answer, or 202 {"action":"waking"} while it runs."""
    import asyncio
    import time as _time
    if not _authorized(request):
        return _json({"ok": False, "error": "unauthorized"}, status=401)
    try:
        data = await request.json()
    except Exception:
        return _json({"ok": False, "error": "bad json"}, status=400)
    agent = str((data or {}).get("agent", "")).strip()
    if not _AGENT_WAKE_ID_RE.fullmatch(agent):
        return _json({"ok": False, "error": "bad agent id"}, status=400)
    refusal = _protected_refusal(request, agent)
    if refusal is not None:
        return _json(refusal, status=403)
    now = _time.monotonic()
    # Every call sweeps every finished wake nobody collected in time, so the map holds only running wakes
    # and results younger than AGENT_WAKE_KEEP_S, whatever ids were asked for once.
    for _a, _e in list(_agent_wakes.items()):
        if _e["task"].done() and now - (_e["done_at"] or now) > AGENT_WAKE_KEEP_S:
            _agent_wakes.pop(_a, None)
    ent = _agent_wakes.get(agent)
    if ent is None:
        ent = {"task": asyncio.ensure_future(_agent_wake_api(agent)), "done_at": None}
        ent["task"].add_done_callback(lambda _t, e=ent: e.__setitem__("done_at", _time.monotonic()))
        _agent_wakes[agent] = ent
    if not ent["task"].done():
        try:
            await asyncio.wait_for(asyncio.shield(ent["task"]), timeout=AGENT_WAKE_FIRST_WAIT_S)
        except asyncio.TimeoutError:
            return _json({"ok": True, "action": "waking", "agent": agent}, status=202)
        except Exception:  # noqa: BLE001 — the task's own result says what happened
            pass
    if _agent_wakes.get(agent) is ent:
        _agent_wakes.pop(agent, None)       # handed over once
    status, body = _agent_wake_result(ent["task"])
    return _json(body, status=status)


# --- RED ALERT report button (deliverable 6, docs/RED_ALERT.md; iOS/watch G18) ------------------
# The phone and watch have ONE base and ONE bearer (this gateway); :8888 is loopback-only for them.
# This is the thin authenticated front door: forward the report to the API, return its JSON verbatim.
_RED_ALERT_CHANNELS = ("ios", "watch")


async def _red_alert_api(method: str, path: str, body=None):
    """Loopback hop to the API; returns (status, json). Patched in tests."""
    import aiohttp   # module-local, like every other aiohttp user in this file
    async with aiohttp.ClientSession() as s:
        if method == "POST":
            async with s.post(f"{API_URL}{path}", json=body, timeout=aiohttp.ClientTimeout(total=150)) as r:
                return r.status, await r.json(content_type=None)
        async with s.get(f"{API_URL}{path}", timeout=aiohttp.ClientTimeout(total=30)) as r:
            return r.status, await r.json(content_type=None)


# ---------------------------------------------------------------------------
# GET/HEAD /upload/<name>: read a sent photo/video/file back so a chat can preview it (every surface
# except the watch). Files only from <data>/state/uploads; the name must be the API's own generated
# form. aiohttp's FileResponse gives Content-Length, HEAD, Range (206), ETag + Last-Modified and 304s.
# The gateway can be Funnel-public, so nothing is ever served in a form a browser executes: only
# image/video/audio go out inline (under a sandbox CSP + nosniff); every other kind (html, txt, pdf,
# office, zip...) is an octet-stream attachment. Every answer, refusals included, carries those headers.
# ?thumb=1: a JPEG, long edge <= 400 px (images: Pillow; video: an ffmpeg frame at ~1 s), cached in
# state/upload-thumbs/, never in uploads/. No thumbnail possible -> 404, never a placeholder.
# Same contract as the fleet gateway: route /upload/{name}, capability flag upload_fetch.
# ---------------------------------------------------------------------------

# Same grammar as the API's SAFE_UPLOAD_ID (api/src/routes/agent-send.ts): `<unix-seconds>_<base36>.<ext>`,
# case-insensitive like the API. An allowlist, so '/', '..', NUL and every other surprise are refused
# before the disk is touched. fullmatch: `$` alone also matches before a trailing newline.
_UPLOAD_NAME_RE = re.compile(r"[0-9]{1,12}_[a-z0-9]{1,16}\.[a-z0-9]{1,8}", re.I)
_UPLOAD_INLINE_TYPES = {
    "png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg", "gif": "image/gif", "webp": "image/webp",
    "mp4": "video/mp4", "mov": "video/quicktime", "m4v": "video/x-m4v", "webm": "video/webm",
    "m4a": "audio/mp4", "mp3": "audio/mpeg", "wav": "audio/wav",
}
_UPLOAD_IMAGE_EXTS = {"png", "jpg", "jpeg", "gif", "webp"}
_UPLOAD_VIDEO_EXTS = {"mp4", "mov", "m4v", "webm"}
_UPLOAD_THUMB_EDGE = 400
_upload_thumb_sem = None   # created lazily inside the running loop


def _upload_headers():
    return {"X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "default-src 'none'; sandbox",
            # A basename's bytes never change (the API names every upload freshly); private = behind auth.
            "Cache-Control": "private, max-age=31536000, immutable"}


def _upload_refusal(error: str, status: int):
    """A refusal with the same sandbox + nosniff headers as a file; never cached."""
    resp = _json({"ok": False, "error": error}, status=status)
    for k, v in _upload_headers().items():
        resp.headers[k] = v
    resp.headers["Cache-Control"] = "private, no-store"
    return resp


def _upload_file(name: str):
    """The file for an upload name, or None. Resolves INSIDE state/uploads and re-checks the parent, so a
    symlink planted in uploads/ cannot point the read anywhere else."""
    if not _UPLOAD_NAME_RE.fullmatch(name or ""):
        return None
    root = (_data_dir() / "state" / "uploads").resolve()
    if (root / name).is_symlink():      # every symlink, even one aimed at another upload
        return None
    try:
        p = (root / name).resolve(strict=True)
    except (OSError, RuntimeError):
        return None
    if p.parent != root or not p.is_file():
        return None
    return p


def _upload_sniff(p: Path):
    """The inline Content-Type the file's BYTES prove, or None. The API keeps no stored type, so the type
    comes from the bytes, never from the name alone. Measured on a real install: 48 of 72 .jpg uploads
    were PNG bytes (devices send PNGs under .jpg), so an exact extension match would turn most photos
    into downloads; the bytes decide the type, the extension only the family."""
    try:
        with open(p, "rb") as f:
            h = f.read(16)
    except OSError:
        return None
    if h.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if h.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if h.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if h[:4] == b"RIFF" and h[8:12] == b"WEBP":
        return "image/webp"
    if h[:4] == b"RIFF" and h[8:12] == b"WAVE":
        return "audio/wav"
    if h.startswith(b"\x1a\x45\xdf\xa3"):
        return "video/webm"
    if h[4:8] in (b"ftyp", b"moov", b"mdat", b"wide", b"free", b"skip"):   # ISO-BMFF / QuickTime
        if h[4:8] == b"ftyp" and h[8:12].startswith((b"M4A", b"M4B")):
            return "audio/mp4"
        if h[4:8] == b"ftyp" and h[8:10] == b"qt":
            return "video/quicktime"
        return "video/mp4"
    if h.startswith(b"ID3") or (len(h) > 1 and h[0] == 0xFF and (h[1] & 0xE0) == 0xE0):
        return "audio/mpeg"
    return None


def _upload_inline_type(p: Path, ext: str):
    """Inline only when the bytes prove a media type in the SAME family as the extension's allowlisted
    type (image/video/audio); the response carries the sniffed type. Anything else -> None (attachment)."""
    claimed = _UPLOAD_INLINE_TYPES.get(ext)
    sniffed = _upload_sniff(p) if claimed else None
    if not sniffed or sniffed.split("/")[0] != claimed.split("/")[0]:
        return None
    return sniffed


def _make_upload_thumb(src: Path, out: Path) -> bool:
    """Write a <=400 px JPEG for an image or a video poster frame. False when it cannot."""
    ext = src.suffix.lower().lstrip(".")
    # Unique per call: two requests for the same uncached thumb run in two threads of one process,
    # so a pid-only name would have both write the same temp file (review of #339).
    import uuid
    tmp = out.with_name(f"{out.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp")
    try:
        if ext in _UPLOAD_IMAGE_EXTS:
            from PIL import Image, ImageOps
            with Image.open(src) as im:          # DecompressionBombError on a hostile size -> except
                im = ImageOps.exif_transpose(im)
                im.thumbnail((_UPLOAD_THUMB_EDGE, _UPLOAD_THUMB_EDGE))
                # No exif= argument: the thumbnail carries NO EXIF/GPS. A thumbnail is what gets cached and
                # passed around; it must never say where a photo was taken.
                im.convert("RGB").save(tmp, "JPEG", quality=80)
        elif ext in _UPLOAD_VIDEO_EXTS:
            import subprocess
            scale = (f"scale='if(gt(iw,ih),{_UPLOAD_THUMB_EDGE},-2)':'if(gt(iw,ih),-2,{_UPLOAD_THUMB_EDGE})'")
            for seek in ("1", "0"):              # a clip shorter than 1 s has no frame there
                r = subprocess.run(["nice", "-n", "19", "ffmpeg", "-nostdin", "-loglevel", "error", "-y",
                                    "-ss", seek, "-i", str(src), "-map_metadata", "-1", "-frames:v", "1", "-vf", scale,
                                    "-f", "image2", "-c:v", "mjpeg", str(tmp)],
                                   capture_output=True, timeout=30)
                if r.returncode == 0 and tmp.exists() and tmp.stat().st_size > 0:
                    break
            else:
                return False
        else:
            return False
        os.replace(tmp, out)
        return True
    except Exception as e:  # noqa: BLE001 -- any decode/ffmpeg failure means "no thumbnail" = 404
        log.info(f"upload thumb failed for {src.name}: {e!r}")
        return False
    finally:
        try:
            tmp.unlink()
        except OSError:
            pass


async def handle_upload_get(request):
    """Logs every request: name, thumb, range, status, principal id. Never a header value."""
    resp = await _upload_get_response(request)
    principal = request.get("principal") if hasattr(request, "get") else None
    log.info(f"upload-get {request.method} name={request.match_info.get('name', '')!r} "
             f"thumb={request.query.get('thumb', '')!r} range={'yes' if request.headers.get('Range') else 'no'} "
             f"status={resp.status} principal={(principal or {}).get('id', '-')}")
    return resp


async def _upload_get_response(request):
    import asyncio
    from aiohttp import web
    p = _upload_file(request.match_info.get("name", ""))
    if p is None:
        return _upload_refusal("not found", 404)
    if p.stat().st_size > UPLOAD_MAX_BYTES:      # nothing the API could have accepted
        return _upload_refusal("file exceeds the upload cap", 413)
    ext = p.suffix.lower().lstrip(".")
    headers = _upload_headers()
    if request.query.get("thumb") == "1":
        global _upload_thumb_sem
        thumbs = _data_dir() / "state" / "upload-thumbs"
        out = thumbs / (p.name + ".jpg")
        if not out.is_file():
            if ext not in _UPLOAD_IMAGE_EXTS | _UPLOAD_VIDEO_EXTS:
                return _upload_refusal("no thumbnail", 404)
            thumbs.mkdir(parents=True, exist_ok=True)
            if _upload_thumb_sem is None:
                _upload_thumb_sem = asyncio.Semaphore(2)
            async with _upload_thumb_sem:
                ok = out.is_file() or await asyncio.to_thread(_make_upload_thumb, p, out)
            if not ok:
                return _upload_refusal("no thumbnail", 404)
        headers["Content-Type"] = "image/jpeg"
        return web.FileResponse(out, headers=headers)
    ctype = _upload_inline_type(p, ext)
    if ctype:
        headers["Content-Type"] = ctype
    else:
        headers["Content-Type"] = "application/octet-stream"
        headers["Content-Disposition"] = f'attachment; filename="{p.name}"'
    return web.FileResponse(p, headers=headers)


# ---------------------------------------------------------------------------
# GET/HEAD /agent-file?seat=<seat>&path=<relative path>: one file from an agent's working folder, for
# a paired device with the `code` scope. Every fence lives in scripts/agent_file.py; this handler adds
# the transport rules: off until [code] roots are configured, never through Tailscale Funnel, a
# per-device rate limit, one audit line per request (never file bytes, never a token), and a refusal
# that never says whether a file exists or holds a secret (one 404 for every refusal). Only loopback and
# tailnet peers are served; the legacy fleet bearer does not hold `code` (device tokens only).
# ---------------------------------------------------------------------------
AGENT_FILE_RATE_PER_MIN = int(os.environ.get("ORCHESTRA_AGENT_FILE_RATE", "60"))
AGENT_FILE_AUDIT_MAX_BYTES = 5 * 1024 * 1024
_agent_file_hits: dict = {}
_code_roots_cache = {"path": None, "mtime": None, "roots": []}


def _code_roots() -> list:
    """[code] roots from the operator's orchestra.toml (ORCHESTRA_CONFIG). None configured -> []."""
    cfg = os.environ.get("ORCHESTRA_CONFIG") or ""
    try:
        mtime = os.stat(cfg).st_mtime if cfg else None
    except OSError:
        mtime = None
    if _code_roots_cache["path"] == cfg and _code_roots_cache["mtime"] == mtime:
        return _code_roots_cache["roots"]
    roots = []
    if mtime is not None:
        try:
            import tomllib
            with open(cfg, "rb") as fh:
                raw = (tomllib.load(fh).get("code") or {}).get("roots") or []
            roots = [str(r) for r in raw if isinstance(r, str) and r.strip()]
        except Exception as e:  # noqa: BLE001 -- an unreadable config means no roots, never a crash
            log.warning(f"agent-file: [code] roots unreadable: {e!r}")
    _code_roots_cache.update(path=cfg, mtime=mtime, roots=roots)
    return roots


def _agent_file_rate_ok(device: str, now: float | None = None) -> bool:
    import time as _t
    now = _t.time() if now is None else now
    hits = [t for t in _agent_file_hits.get(device, []) if now - t < 60.0]
    if len(hits) >= AGENT_FILE_RATE_PER_MIN:
        _agent_file_hits[device] = hits
        return False
    hits.append(now)
    _agent_file_hits[device] = hits
    return True


# Belt to the Funnel header: a request served must come from this host or the tailnet. Tailscale
# serve/funnel proxies arrive from loopback; direct tailnet peers from these ranges. LIMIT: behind a
# reverse proxy (tailscale serve included) every request is from loopback, so this check cannot tell
# a Funnel request from a tailnet one there; the Funnel header and listener separation (no public
# entry targeting the gateway port) carry that case. See orchestra.example.toml [code].
_AGENT_FILE_PEER_NETS = ("127.0.0.0/8", "::1/128", "100.64.0.0/10", "fd7a:115c:a1e0::/48")


def _agent_file_peer(request) -> str:
    return str(getattr(request, "remote", "") or "")


def _agent_file_peer_ok(peer: str) -> bool:
    import ipaddress
    try:
        ip = ipaddress.ip_address(peer.split("%", 1)[0])
    except ValueError:
        return False
    if getattr(ip, "ipv4_mapped", None):
        ip = ip.ipv4_mapped
    return any(ip in ipaddress.ip_network(n) for n in _AGENT_FILE_PEER_NETS)


def _agent_file_audit(rec: dict) -> None:
    try:
        d = _data_dir() / "logs"
        d.mkdir(parents=True, exist_ok=True)
        path = d / "agent-file-audit.jsonl"
        try:                                   # one rollover keeps growth bounded (~2 x the cap)
            if path.stat().st_size > AGENT_FILE_AUDIT_MAX_BYTES:
                os.replace(path, d / "agent-file-audit.jsonl.1")
        except OSError:
            pass
        fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, "a") as fh:
            fh.write(json.dumps(rec) + "\n")
    except OSError as e:
        log.warning(f"agent-file audit write failed: {e!r}")


def _agent_file_headers() -> dict:
    return {"X-Content-Type-Options": "nosniff", "Content-Security-Policy": "default-src 'none'; sandbox",
            "Cache-Control": "private, no-store"}


def _agent_file_device_hashes() -> frozenset:
    try:
        return frozenset(str(r.get("token_sha256") or "") for r in _device_store()._all() if r.get("token_sha256"))
    except Exception:  # noqa: BLE001 -- the name and pattern checks still stand
        return frozenset()


# ---- the register peer (friday): thin routes over scripts/accountability/peer_api.py + transcripts_api.py ----------
# Each calls ONE pure function (status, dict) in an executor (they block on sqlite and subprocesses) with the token's
# LABEL as the principal: peer_api keys its peers, read profiles and deciders on it ("friday"), and the mint refuses a
# second live device with a peer label (device_tokens.PEER_LABELS). Tailnet only: a Funnel request or a peer outside
# loopback/tailnet is a 404. Bodies are never logged.
def _peer_label(request) -> str:
    try:
        return str((request.get("principal") or {}).get("label") or "")
    except Exception:  # noqa: BLE001
        return ""


async def _peer_route(request, call, *, body=False):
    import asyncio
    if request.headers.get("Tailscale-Funnel-Request") or not _agent_file_peer_ok(_agent_file_peer(request)):
        return _json({"ok": False, "error": "not found"}, status=404)
    principal = _peer_label(request)
    data = {}
    if body:
        try:
            data = await request.json()
        except Exception:  # noqa: BLE001 — bad JSON: the function answers 400 on {}
            data = {}
        if not isinstance(data, dict):
            data = {}
    try:
        status, out = await asyncio.get_event_loop().run_in_executor(None, lambda: call(principal, data))
    except Exception as e:  # noqa: BLE001 — never a stack trace or a body in the answer
        log.warning(f"peer route {request.method} {request.match_info.route.resource.canonical} failed for "
                    f"{principal or '-'}: {type(e).__name__}")
        return _json({"ok": False, "error": "internal error"}, status=500)
    # the route's pattern, never the raw path: an obligation or item id stays out of the log
    log.info(f"peer route {request.method} {request.match_info.route.resource.canonical} {principal or '-'} -> {status}")
    return _json(out if isinstance(out, dict) else {"result": out}, status=int(status))


def _peer_api():
    # `accountability.*`, as the modules import each other (scripts/ is on sys.path): one module copy, not two
    from accountability import peer_api
    return peer_api


def _transcripts_api():
    from accountability import transcripts_api
    return transcripts_api


def _int_query(request, name, default):
    raw = request.query.get(name)
    if raw is None or raw == "":
        return default
    return int(raw)        # ValueError -> the route answers 400


async def handle_register_get(request):
    q, mi = request.query, request.match_info
    path = request.match_info.route.resource.canonical
    api = _peer_api()
    if path == "/register/ingest":
        try:
            hours = _int_query(request, "hours", 24)      # only this route reads hours
        except ValueError:
            return _json({"ok": False, "error": "hours must be a whole number"}, status=400)
        return await _peer_route(request, lambda p, _: api.ingest_summary(p, hours=hours))
    calls = {
        "/register/open": lambda p, _: api.open_obligations(p),
        "/register/cards": lambda p, _: api.pending_cards(p),
        "/register/check": lambda p, _: api.check(p, person=q.get("person", ""), what=q.get("what", ""),
                                                 direction=q.get("direction", "promised")),
        "/register/obligation/{id}": lambda p, _: api.obligation(p, mi.get("id", "")),
        "/register/item/{id}": lambda p, _: api.item(p, mi.get("id", "")),
    }
    return await _peer_route(request, calls[path])


async def handle_register_post(request):
    api = _peer_api()
    path = request.match_info.route.resource.canonical
    fn = {"/register/commission": api.commission, "/register/status": api.set_status, "/register/card": api.card,
          "/register/decide": api.decide, "/register/obligation": api.obligation_action}[path]
    got = {}

    def call(p, b):
        got["r"] = fn(p, b)
        return got["r"]
    resp = await _peer_route(request, call, body=True)
    r = got.get("r")
    if path == "/register/decide" and isinstance(r, tuple) and int(r[0]) == 200 and isinstance(r[1], dict) \
            and r[1].get("card_id"):
        import asyncio
        asyncio.get_event_loop().run_in_executor(None, _voice_receipt_blocking, str(r[1]["card_id"]))
    return resp


# (card id, answered_at) of every voice receipt that reached a device from this gateway: a replayed decide (same ref)
# answers 200 again but the person hears about one answer once. A receipt in flight is held in the second set, so two
# replays at once send one; a receipt that reached nothing is not recorded, so the next replay tries again.
_VOICE_RECEIPTS_SENT: set = set()
_VOICE_RECEIPTS_INFLIGHT: set = set()


def _voice_receipt_blocking(card_id):
    """One push per voice answer: "Friday answered <question>: <picked>" with a Reopen action (Shaw's apr_9eb1c247
    ruling). Sent only for a card whose CURRENT answer is a stamped friday_voice answer (approval_schema.voice_quote),
    from this process (the APNs provider token lives here). Never raises; logs what happened."""
    try:
        import scripts.apns_sender as A
        from approval_schema import voice_quote
        row = ApprovalStore().get(card_id)
        if not row or voice_quote(row) is None:
            log.info(f"voice receipt: {card_id} is not a voice answer now; no push")
            return
        key = (card_id, row.get("answered_at"))
        with _APNS_LOCK:
            if key in _VOICE_RECEIPTS_SENT or key in _VOICE_RECEIPTS_INFLIGHT:
                return
            _VOICE_RECEIPTS_INFLIGHT.add(key)
        try:
            got = _voice_receipt_send(A, A.card_from_voice_receipt(row))
            if got.get("sent", 0) >= 1:
                with _APNS_LOCK:
                    _VOICE_RECEIPTS_SENT.add(key)
        finally:
            with _APNS_LOCK:
                _VOICE_RECEIPTS_INFLIGHT.discard(key)
    except Exception as e:  # noqa: BLE001 — a receipt fault never touches the answer, which already landed
        log.warning(f"voice receipt: {card_id} failed: {type(e).__name__}")


def _voice_receipt_send(A, card) -> dict:
    """The receipt itself, never a burst summary: a summary has no Reopen action, and this push is the person's one
    way to undo a voice answer from the banner. So it skips the burst cap (one per voice answer, not a flood)."""
    cfg = A.load_config()
    problem = cfg.problem()
    if problem:
        log.info(f"voice receipt: {card['id']} not pushed ({problem})")
        return {"sent": 0, "reason": problem}
    provider, post, _cap = _apns_state(cfg)
    targets = A.choose_targets(push_targets())
    if not targets:
        log.info(f"voice receipt: {card['id']} not pushed (no_tokens)")
        return {"sent": 0, "reason": "no_tokens"}
    got = A.send_card(card, targets, provider=provider, post=post, unregister=_push_store().remove_unregistered)
    log.info("push/send " + json.dumps({"card": card["id"], "kind": card["kind"], "verdict": "voice_receipt",
                                        "category": got.get("category"), "sent": got["sent"],
                                        "failed": got["failed"], "results": got["results"]}))
    return got


def device_receipt(text) -> dict:
    """A plain-words security receipt to the owner's paired devices (gm msg_63d4be01): an admin phone was paired, or a
    device revoked. No code, no token and no action buttons; it never raises (the act it reports is already done)."""
    try:
        import time as _time
        import scripts.apns_sender as A
        cfg = A.load_config()
        problem = cfg.problem()
        if problem:
            log.info(f"device receipt: not pushed ({problem})")
            return {"sent": 0, "reason": problem}
        provider, post, _cap = _apns_state(cfg)
        targets = A.choose_targets(push_targets())
        if not targets:
            log.info("device receipt: not pushed (no_tokens)")
            return {"sent": 0, "reason": "no_tokens"}
        payload = {"aps": {"alert": {"title": "Orchestra", "body": str(text)}, "sound": "default",
                           "thread-id": "orchestra-devices"}, "deep_link": "orchestra://settings"}
        got = A.send_payload(payload, f"device-{int(_time.time() * 1000)}", targets, provider=provider, post=post,
                             unregister=_push_store().remove_unregistered)
        log.info("push/send " + json.dumps({"verdict": "device_receipt", "sent": got["sent"], "failed": got["failed"],
                                            "results": got["results"]}))
        return got
    except Exception as e:  # noqa: BLE001
        log.warning(f"device receipt: failed: {type(e).__name__}")
        return {"sent": 0, "reason": type(e).__name__}


#: A revoke is receipted only this soon after it happened, and once per device (gateway memory: the window is short).
REVOKED_RECEIPT_WINDOW_S = 120
_revoked_receipted: set = set()


async def handle_device_revoked(request):
    """POST /device/revoked {device_id} -> 202 queued | 400 | 403 | 404 | 409. The web panel's revoke runs in the API
    (scripts/device_pair.py); the API then asks HERE for the plain-words receipt, so pushes sign in the one process
    that caches the APNs provider token, and a slow APNs never holds the revoke's answer. Only the API service with the
    fleet bearer (as /auth/*); only for a device revoked in the last REVOKED_RECEIPT_WINDOW_S; once per device. The
    push runs after the answer, in the executor."""
    import asyncio
    import time as _time
    if not _authorized(request):
        return _json({"ok": False, "error": "unauthorized"}, status=401)
    _, principal = _resolved_principal(request)
    if not (principal and principal.get("id") == "legacy" and _peer_is_api(request)):
        return _json({"ok": False, "error": "Only the API service reports a revoke."}, status=403)
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = None
    device_id = str((body or {}).get("device_id") or "") if isinstance(body, dict) else ""
    if not re.fullmatch(r"[0-9a-f]{16}", device_id):
        return _json({"ok": False, "error": "device_id must be a device id"}, status=400)
    rec = next((r for r in _device_store().list() if r.get("id") == device_id), None)
    if rec is None:
        return _json({"ok": False, "error": "No such device."}, status=404)
    try:
        revoked_at = float(rec.get("revoked_at") or 0)
    except (TypeError, ValueError):
        revoked_at = 0.0
    if not revoked_at or _time.time() - revoked_at > REVOKED_RECEIPT_WINDOW_S:
        return _json({"ok": False, "error": "That device was not just revoked."}, status=409)
    if device_id in _revoked_receipted:
        return _json({"ok": False, "error": "Already sent."}, status=409)
    _revoked_receipted.add(device_id)
    from scripts import device_pair
    asyncio.get_event_loop().run_in_executor(None, device_receipt, device_pair.revoked_text(rec.get("label")))
    return _json({"ok": True, "queued": True}, status=202)


async def handle_transcripts(request):
    q = request.query
    api = _transcripts_api()
    if request.match_info.route.resource.canonical == "/transcripts/find":
        try:
            limit = _int_query(request, "limit", None)
        except ValueError:
            return _json({"ok": False, "error": "limit must be a whole number"}, status=400)
        kw = {k: q[k] for k in ("person", "date_from", "date_to", "topic") if q.get(k)}
        if limit is not None:
            kw["limit"] = limit
        return await _peer_route(request, lambda p, _: api.find(p, **kw))
    try:
        around = _int_query(request, "around_s", None)
        from_turn = _int_query(request, "from_turn", None)
    except ValueError:
        return _json({"ok": False, "error": "around_s and from_turn must be whole numbers"}, status=400)
    kw = {"mode": q.get("mode", "gist")}
    if q.get("at"):
        kw["at"] = q["at"]
    if around is not None:
        kw["around_s"] = around
    if from_turn is not None:
        kw["from_turn"] = from_turn
    return await _peer_route(request, lambda p, _: api.pull(p, ref=q.get("ref", ""), **kw))


async def handle_agent_file(request):
    import asyncio
    import time as _t
    from aiohttp import web
    import agent_file as AF
    principal = request.get("principal") if hasattr(request, "get") else None
    device = str((principal or {}).get("id") or "-")
    seat = request.query.get("seat", "")
    path = request.query.get("path", "")
    rec = {"ts": round(_t.time(), 3), "device": device, "seat": seat[:128], "path": path[:AF.MAX_PATH_LEN],
           "method": request.method}

    def answer(status, reason, *, body=None, ctype=None, inline=False, name=None, n=0):
        rec.update(status=status, reason=reason, bytes=n)
        _agent_file_audit(rec)
        headers = _agent_file_headers()
        if body is None:
            msg = {404: "not found", 429: "too many requests"}.get(status, "refused")
            resp = _json({"ok": False, "error": msg}, status=status)
            for k, v in headers.items():
                resp.headers[k] = v
            return resp
        headers["Content-Type"] = ctype
        safe = re.sub(r"[^A-Za-z0-9._-]", "_", name or "file")[:128]
        headers["Content-Disposition"] = f'{"inline" if inline else "attachment"}; filename="{safe}"'
        return web.Response(body=body, status=200, headers=headers)

    if request.headers.get("Tailscale-Funnel-Request"):
        return answer(404, "funnel")
    if not _agent_file_peer_ok(_agent_file_peer(request)):
        return answer(404, "peer-not-local-or-tailnet")
    if not _agent_file_rate_ok(device):
        return answer(429, "rate-limited")
    try:
        roots = _code_roots()
        reg = _load_json(_data_dir() / "registry.json") or {}
        entry = ((reg.get("agents") or {}) if isinstance(reg, dict) else {}).get(seat)
        cwd = entry.get("cwd") if isinstance(entry, dict) else None
        if not cwd:
            raise AF.Refused("seat-not-registered")
        root = AF.seat_root(cwd, roots, home=Path.home(), data_dir=_data_dir())
        rel, data = await asyncio.to_thread(AF.read_file, root, path, fleet_token=gateway_token(),
                                            device_hashes=_agent_file_device_hashes())
    except AF.Refused as e:
        # ONE answer for every refusal, a secret-shaped file included: a distinct status would hand the
        # caller a list of the files that hold secrets (gm). The reason goes to the audit only.
        return answer(404, e.reason)
    rec["resolved"] = str(rel)[:AF.MAX_PATH_LEN]
    ctype, inline = AF.content_type(data)
    return answer(200, "ok", body=data, ctype=ctype, inline=inline, name=rel.name, n=len(data))


async def handle_red_alert_report(request):
    if not _authorized(request):
        return _json({"ok": False, "error": "unauthorized"}, status=401)
    try:
        data = await request.json()
    except Exception:
        return _json({"ok": False, "error": "bad json"}, status=400)
    if not isinstance(data, dict):
        return _json({"ok": False, "error": "bad json"}, status=400)
    channel = data.get("channel") if data.get("channel") in _RED_ALERT_CHANNELS else "ios"
    body = {"seat": str(data.get("seat") or ""), "kind": str(data.get("kind") or ""),
            "words": str(data.get("words") or ""), "channel": channel}
    try:
        status, payload = await _red_alert_api("POST", "/api/red-alert/report", body)
    except Exception as e:  # noqa: BLE001
        return _json({"ok": False, "error": f"api unreachable: {e}"}, status=502)
    if not isinstance(payload, dict):
        payload = {"ok": False, "error": "bad api response"}
    return _json(payload, status=status)


# --- New Agent from a paired device (iOS/macOS "+", the web form's #392/#413 flow) ---------------
# Thin front door to the API's own routes (api/src/routes/agents-new.ts, runtimes-available.ts): the
# phone has ONE base and ONE bearer (this gateway). The API answers; the gateway only decides WHO
# may ask, and what a DEVICE may create: a worker under a registered parent. No orphan seat and no
# GM from a device (the web form keeps both, for a fresh install's first agent).
async def _new_agent_api(method: str, path: str, body=None):
    """Loopback hop to the API; returns (status, json). Patched in tests."""
    import aiohttp
    async with aiohttp.ClientSession() as s:
        if method == "POST":
            # A create runs spawn-agent.sh and waits for the session: allow for a slow CLI start.
            async with s.post(f"{API_URL}{path}", json=body or {},
                              timeout=aiohttp.ClientTimeout(total=150)) as r:
                return r.status, await r.json(content_type=None)
        async with s.get(f"{API_URL}{path}", timeout=aiohttp.ClientTimeout(total=30)) as r:
            return r.status, await r.json(content_type=None)


async def _new_agent_forward(method, path, body=None):
    try:
        status, payload = await _new_agent_api(method, path, body)
    except Exception as e:  # noqa: BLE001
        return _json({"ok": False, "error": f"api unreachable: {e}"}, status=502)
    return _json(payload, status=status)


def _new_agent_refusal(request):
    """None, or the 401/403 for a caller that may not create or probe: a person's surface only
    (a paired device's own token, or X-Actor operator|interactive|app), never an automation."""
    if not _authorized(request):
        return _json({"ok": False, "error": "unauthorized"}, status=401)
    if not _is_person_surface(request):
        return _json({"ok": False, "error": "a new agent is created by a person: send X-Actor "
                      "operator|interactive|app, or use a paired device"}, status=403)
    return None


async def handle_runtimes_available(request):
    if not _authorized(request):
        return _json({"ok": False, "error": "unauthorized"}, status=401)
    return await _new_agent_forward("GET", "/api/runtimes/available")


async def handle_runtimes_available_refresh(request):
    refusal = _new_agent_refusal(request)
    if refusal is not None:
        return refusal
    return await _new_agent_forward("POST", "/api/runtimes/available/refresh")


async def handle_agents_new_parents(request):
    if not _authorized(request):
        return _json({"ok": False, "error": "unauthorized"}, status=401)
    return await _new_agent_forward("GET", "/api/agents/new/parents")


async def handle_agents_new(request):
    """POST /agents/new {name, task?, runtime?, role?, parent} -> the API's answer, verbatim
    (200 {ok,id,session,...}; 400/409/502 {reason}). From a device the parent is REQUIRED (a
    registered seat; the API checks it) and a GM is refused: the seat joins an existing tree."""
    refusal = _new_agent_refusal(request)
    if refusal is not None:
        return refusal
    try:
        data = await request.json()
    except Exception:
        return _json({"ok": False, "error": "bad json"}, status=400)
    if not isinstance(data, dict):
        return _json({"ok": False, "error": "bad json"}, status=400)
    if data.get("gm"):
        return _json({"ok": False, "reason": "gm_not_from_device",
                      "error": "a General Manager is created from the web form, not a device"}, status=400)
    parent = data.get("parent")
    if not isinstance(parent, str) or not parent.strip():
        return _json({"ok": False, "reason": "parent_required",
                      "error": "a new agent reports to an existing one: choose its parent"}, status=400)
    body = {"parent": parent.strip()}
    for k in ("name", "task", "runtime", "role"):
        if isinstance(data.get(k), str):
            body[k] = data[k]
    return await _new_agent_forward("POST", "/api/agents/new", body)


async def handle_red_alert_reports(request):
    if not _authorized(request):
        return _json({"ok": False, "error": "unauthorized"}, status=401)
    st = request.query.get("status", "")
    path = "/api/red-alert/reports" + (f"?status={st}" if st in ("open", "repairing", "awaiting-approval", "resolved") else "")
    try:
        status, payload = await _red_alert_api("GET", path)
    except Exception as e:  # noqa: BLE001
        return _json({"ok": False, "error": f"api unreachable: {e}"}, status=502)
    return _json(payload, status=status)


# Watch push-to-talk: a PTT utterance is tiny (<=30 s of 16k mono AAC ~ 60 KB), so cap well below the
# 100 MB general upload cap. The core STT->brain->TTS turn runs on arturo-proxy (:5071) where the brain
# lives; this route is the thin AUTHENTICATED front door that forwards on loopback (same trust model as
# ARTURO_FINALIZE_URL). See services/arturo/SPEC_watch-ptt-endpoint.md.
PTT_MAX_BYTES = int(os.environ.get("WATCH_GATEWAY_PTT_MAX", str(1_000_000)))
ARTURO_PTT_URL = os.environ.get("ARTURO_PTT_URL") or (_loopback("ORCHESTRA_ARTURO_PORT", 5071) + "/ptt")


async def handle_arturo_ptt(request):
    """POST /arturo/ptt — Bearer-authed thin proxy. Reads the multipart {audio, conversation_id,
    turn_id}, forwards to the loopback arturo-proxy /ptt, and returns its JSON verbatim (reply_text,
    stt_text, audio base64 mp3, or an honest error code)."""
    if not _authorized(request):
        return _json({"ok": False, "error": "unauthorized"}, status=401)
    import aiohttp
    try:
        reader = await request.multipart()
    except Exception:
        return _json({"ok": False, "error": "multipart body required"}, status=400)

    audio_bytes = None
    audio_filename = "audio.m4a"
    audio_ct = "application/octet-stream"
    conversation_id = ""
    turn_id = ""
    field = await reader.next()
    while field is not None:
        if field.name == "audio":
            chunks, total = [], 0
            while True:
                chunk = await field.read_chunk(256 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > PTT_MAX_BYTES:
                    return _json({"ok": False, "error": "too_large"}, status=413)
                chunks.append(chunk)
            audio_bytes = b"".join(chunks)
            audio_filename = field.filename or "audio.m4a"
            audio_ct = field.headers.get("Content-Type", "application/octet-stream")
        elif field.name == "conversation_id":
            conversation_id = (await field.text())[:200]
        elif field.name == "turn_id":
            turn_id = (await field.text())[:200]
        field = await reader.next()

    if not audio_bytes:
        return _json({"ok": False, "error": "audio field required"}, status=400)

    data = aiohttp.FormData()
    data.add_field("audio", audio_bytes, filename=audio_filename, content_type=audio_ct)
    data.add_field("conversation_id", conversation_id)
    data.add_field("turn_id", turn_id)
    import asyncio
    try:
        async with aiohttp.ClientSession() as s:
            async with s.post(ARTURO_PTT_URL, data=data, headers=_arturo_principal_headers(request),
                              timeout=aiohttp.ClientTimeout(total=30)) as r:
                body = await r.json(content_type=None)
                return _json(body, status=r.status)
    except asyncio.TimeoutError:
        log.warning("handle_arturo_ptt: upstream :5071/ptt timed out")
        return _json({"ok": False, "error": "timeout"}, status=504)
    except Exception as e:  # noqa: BLE001
        # log the detail; do NOT leak the raw exception string to the client
        log.error(f"handle_arturo_ptt: upstream unreachable: {e}")
        return _json({"ok": False, "error": "arturo unreachable"}, status=502)


# --- item C: web composer dictation (record-then-transcribe, no vendor key) -----------------------
# Bearer front door for :5071/transcribe. Same shape as /arturo/ptt (multipart, loopback forward),
# SEPARATE limits: a MediaRecorder clip is webm/opus (Chrome, Firefox) or mp4 (Safari), capped at
# 10 MB (services/arturo/ptt.py MAX_TRANSCRIBE_BYTES) — the watch's 1 MB m4a rule is untouched.
# Timeout ladder: proxy 25 s < gateway 35 s < api 40 s, so nothing is orphaned.
TRANSCRIBE_MAX_BYTES = int(os.environ.get("WATCH_GATEWAY_TRANSCRIBE_MAX", str(10_000_000)))
ARTURO_TRANSCRIBE_URL = os.environ.get("ARTURO_TRANSCRIBE_URL") or (_loopback("ORCHESTRA_ARTURO_PORT", 5071) + "/transcribe")


async def handle_arturo_transcribe(request):
    """POST /arturo/transcribe — Bearer-authed thin proxy: multipart {audio} -> :5071/transcribe,
    status + JSON passed through verbatim ({ok,text,backend,ms} | no_speech | stt_unavailable ...)."""
    if not _authorized(request):
        return _json({"ok": False, "error": "unauthorized"}, status=401)
    import aiohttp
    try:
        reader = await request.multipart()
    except Exception:
        return _json({"ok": False, "error": "multipart body required"}, status=400)
    audio_bytes, audio_filename, audio_ct = None, "audio.webm", "application/octet-stream"
    field = await reader.next()
    while field is not None:
        if field.name == "audio":
            chunks, total = [], 0
            while True:
                chunk = await field.read_chunk(256 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > TRANSCRIBE_MAX_BYTES:
                    return _json({"ok": False, "error": "too_large"}, status=413)
                chunks.append(chunk)
            audio_bytes = b"".join(chunks)
            audio_filename = field.filename or "audio.webm"
            audio_ct = field.headers.get("Content-Type", "application/octet-stream")
        field = await reader.next()
    if not audio_bytes:
        return _json({"ok": False, "error": "audio field required"}, status=400)
    data = aiohttp.FormData()
    data.add_field("audio", audio_bytes, filename=audio_filename, content_type=audio_ct)
    import asyncio
    try:
        async with aiohttp.ClientSession() as s:
            async with s.post(ARTURO_TRANSCRIBE_URL, data=data,
                              timeout=aiohttp.ClientTimeout(total=35)) as r:
                body = await r.json(content_type=None)
                return _json(body, status=r.status)
    except asyncio.TimeoutError:
        log.warning("handle_arturo_transcribe: upstream :5071/transcribe timed out")
        return _json({"ok": False, "error": "timeout"}, status=504)
    except Exception as e:  # noqa: BLE001
        log.error(f"handle_arturo_transcribe: upstream unreachable: {e}")
        return _json({"ok": False, "error": "arturo unreachable"}, status=502)


# --- v2/(b) Watch-Arturo stream relay thin proxies (ARCHITECTURE-B.md; auth+forward ONLY,
# all relay logic lives on :5071 behind ARTURO_STREAM_RELAY; flag-off :5071 404s and these
# forward that 404 honestly). Same trust model as /arturo/ptt: Bearer here, loopback upstream.
ARTURO_PTT_STREAM_BASE = os.environ.get("ARTURO_PTT_STREAM_BASE") or (_loopback("ORCHESTRA_ARTURO_PORT", 5071) + "/ptt/stream")
PTT_STREAM_CHUNK_MAX = 256 * 1024


async def _stream_forward(request, method, path, body=None, params=None, timeout_s=30):
    import aiohttp
    import asyncio
    headers = {"X-Conversation-Id": request.headers.get("X-Conversation-Id", ""),
               # G1': who is calling, so Arturo can record the call's caller at its first chunk
               **_arturo_principal_headers(request)}
    # item(1) surface stamp (DEC-1789341362142252): forward the phone's X-Surface: phone through to
    # :5071 so the relay journal attributes the call. Additive; the watch sends none (defaults watch).
    _surface = request.headers.get("X-Surface")
    if _surface:
        headers["X-Surface"] = _surface
    try:
        async with aiohttp.ClientSession() as s:
            async with s.request(method, f"{ARTURO_PTT_STREAM_BASE}{path}", data=body,
                                 params=params, headers=headers,
                                 timeout=aiohttp.ClientTimeout(total=timeout_s)) as r:
                out = await r.json(content_type=None)
                return _json(out, status=r.status)
    except asyncio.TimeoutError:
        return _json({"ok": False, "error": "timeout"}, status=504)
    except Exception as e:  # noqa: BLE001
        log.error(f"ptt/stream forward {path}: upstream unreachable: {e}")
        return _json({"ok": False, "error": "arturo unreachable"}, status=502)


async def handle_arturo_ptt_stream_audio(request):
    """POST /arturo/ptt/stream/audio — raw PCM delta body + X-Conversation-Id header."""
    if not _authorized(request):
        return _json({"ok": False, "error": "unauthorized"}, status=401)
    body = await request.read()
    if len(body) > PTT_STREAM_CHUNK_MAX:
        return _json({"ok": False, "error": "too_large"}, status=413)
    return await _stream_forward(request, "POST", "/audio", body=body, timeout_s=10)


async def handle_arturo_ptt_stream_events(request):
    """GET /arturo/ptt/stream/events?cursor=&wait= — long-poll cursor forward."""
    if not _authorized(request):
        return _json({"ok": False, "error": "unauthorized"}, status=401)
    params = {k: request.query.get(k, "") for k in ("cursor", "wait", "conversation_id") if k in request.query}
    return await _stream_forward(request, "GET", "/events", params=params, timeout_s=35)


async def handle_arturo_ptt_stream_end(request):
    """POST /arturo/ptt/stream/end — close the conversation's relay (drives server finalize)."""
    if not _authorized(request):
        return _json({"ok": False, "error": "unauthorized"}, status=401)
    return await _stream_forward(request, "POST", "/end", timeout_s=15)


# GET /arturo/gptlive/ws — native GPT-Live from the iOS app. The scope middleware has already refused a caller without `ptt`
# (401/403) BEFORE any upgrade. The gateway connects to arturo's native service (services/arturo/native,
# its own tmux service, NOT arturo-proxy) FIRST, with the principal it builds itself, and accepts the
# device's upgrade only once arturo has: any 4xx/5xx arturo answers before the upgrade reaches the
# device as-is (503 = ARTURO_NATIVE_GPTLIVE off, the one "native is off" signal); unreachable -> 502.
# Frames pass verbatim both ways (text and binary); the protocol inside belongs to arturo + the app.
ARTURO_GPTLIVE_WS_URL = os.environ.get("ARTURO_GPTLIVE_WS_URL", "ws://127.0.0.1:5076/native/ws")
GPTLIVE_MAX_SESSIONS = 4          # gateway-wide; a 5th upgrade -> 429
GPTLIVE_IDLE_S = 120.0            # no frame either way this long -> both sides closed 1000 "idle"
GPTLIVE_HEARTBEAT_S = 20.0        # ping the device; a dead phone is noticed without a frame
GPTLIVE_MAX_MSG = 4 * 1024 * 1024
#: device id -> 1 while its session is live (one per device; a second upgrade -> 409)
_GPTLIVE_SESSIONS: dict = {}
#: (device ws, arturo ws) for every relay currently pumping, so on_shutdown can close them: an open
#: native call otherwise holds aiohttp's shutdown past restart_watch_gateway.sh's wait.
_GPTLIVE_LIVE: set = set()
#: set by on_shutdown: a pump that ends now ends BECAUSE of the restart, so both sides get 1001
#: "gateway restart", never a 1011 "arturo dropped" from whichever socket closed first.
_GPTLIVE_STOPPING = [False]


async def _gptlive_on_shutdown(app):
    _GPTLIVE_STOPPING[0] = True
    for dev_ws, up_ws in list(_GPTLIVE_LIVE):
        for w in (up_ws, dev_ws):
            try:
                await w.close(code=1001, message=b"gateway restart")
            except Exception as e:  # noqa: BLE001 — one stuck socket must not stop the rest closing
                log.warning(f"gptlive: shutdown close failed: {e}")


def _ws_close_code(code, fallback):
    """A code we may SEND: 1005/1006/None are receive-only (no frame / abnormal)."""
    return code if isinstance(code, int) and (1000 <= code <= 1003 or 1007 <= code <= 1014
                                              or 3000 <= code <= 4999) else fallback


async def handle_arturo_gptlive_ws(request):
    import aiohttp
    import asyncio
    from aiohttp import web
    # Setup timing, one log line per call (measurement only): where a call's seconds go between the device's upgrade
    # reaching this handler and both sockets being open. gm 11-30: 2-3 s of a 5-6 s tap-to-greeting was in here.
    _clock = asyncio.get_running_loop().time
    import time as _time
    _t0 = _clock()
    _wall = _time.time() - _t0                   # loop clock -> UTC epoch, for joining with native's and the phone's stamps
    ran, principal = _resolved_principal(request)
    _t_principal = _clock()
    if not ran or not principal:                 # defence in depth; the middleware refused first
        return _json({"ok": False, "error": "unauthorized"}, status=401)
    if _ws_offers_protocols_without_v1(request):
        return _json({"ok": False, "error": f"offer {WS_SUBPROTOCOL!r} when offering subprotocols"},
                     status=400)
    # Validate the device's handshake BEFORE any upstream session (security review (d)): a malformed but
    # authenticated upgrade used to open an arturo-native session that ws.prepare then refused. can_prepare
    # checks the upgrade headers without performing the handshake, so arturo's own refusals (403/503) still
    # reach the device as an HTTP status before the upgrade, as the contract says.
    if not web.WebSocketResponse(protocols=(WS_SUBPROTOCOL,)).can_prepare(request).ok:
        return _json({"ok": False, "error": "not a valid WebSocket upgrade"}, status=400)
    dev = principal.get("id")
    if dev in _GPTLIVE_SESSIONS:
        return _json({"ok": False, "error": "a GPT-Live session is already open for this device"}, status=409)
    if len(_GPTLIVE_SESSIONS) >= GPTLIVE_MAX_SESSIONS:
        return _json({"ok": False, "error": "too many GPT-Live sessions"}, status=429)
    _GPTLIVE_SESSIONS[dev] = 1                   # reserve before any await, so two upgrades cannot race
    try:
        # never forward a credential-shaped query param upstream (security re-review 10-16 #2): a client that
        # wrongly sends ?token= must not land it in arturo-native's logs
        from urllib.parse import urlencode
        _q = [(k, v) for k, v in request.query.items() if k.lower() not in ("token", "access_token", "bearer")]
        upstream_url = ARTURO_GPTLIVE_WS_URL + (("?" + urlencode(_q)) if _q else "")
        session = aiohttp.ClientSession()
        try:
            try:
                up_headers = _arturo_principal_headers(request, voice=True)
                up_headers["X-Arturo-Device"] = str(dev)           # built here; a client's own never passes
                _t_connect = _clock()
                up = await session.ws_connect(upstream_url, headers=up_headers,
                                              max_msg_size=GPTLIVE_MAX_MSG, autoping=True,
                                              timeout=aiohttp.ClientWSTimeout(ws_close=5))
            except aiohttp.WSServerHandshakeError as e:
                st = e.status if 400 <= (e.status or 0) <= 599 else 502
                return _json({"ok": False, "error": f"arturo refused GPT-Live ({e.status})"}, status=st)
            except (aiohttp.ClientError, OSError, asyncio.TimeoutError) as e:
                log.warning(f"gptlive: arturo unreachable: {e}")
                return _json({"ok": False, "error": "arturo unreachable"}, status=502)
            ws = web.WebSocketResponse(heartbeat=GPTLIVE_HEARTBEAT_S, max_msg_size=GPTLIVE_MAX_MSG,
                                       protocols=(WS_SUBPROTOCOL,))
            _t_native = _clock()
            try:
                await ws.prepare(request)
                _t_device = _clock()
                log.info(f"gptlive: setup dev={dev} principal_ms={(_t_principal - _t0) * 1000:.0f} "
                         f"pre_connect_ms={(_t_connect - _t_principal) * 1000:.0f} "
                         f"native_connect_ms={(_t_native - _t_connect) * 1000:.0f} "
                         f"device_accept_ms={(_t_device - _t_native) * 1000:.0f} "
                         f"total_ms={(_t_device - _t0) * 1000:.0f} upgrade_at={_t0 + _wall:.3f} "
                         f"native_accepted_at={_t_native + _wall:.3f} device_prepared_at={_t_device + _wall:.3f}")
                _GPTLIVE_LIVE.add((ws, up))
                await _gptlive_pump(request, ws, up)
            finally:
                _GPTLIVE_LIVE.discard((ws, up))
                if not up.closed:
                    await up.close()
            return ws
        finally:
            await session.close()
    finally:
        _GPTLIVE_SESSIONS.pop(dev, None)


async def _gptlive_pump(request, dev_ws, up_ws):
    """Shovel frames until one side ends, then close the other with that side's code + reason
    (device vanished -> 1001 upstream; arturo dropped abnormally -> 1011 to the device), or both
    with 1000 "idle" after GPTLIVE_IDLE_S with no frame either way."""
    import aiohttp
    import asyncio
    loop = asyncio.get_running_loop()
    last = [loop.time()]
    ended = {}
    # Relay timing (measurement only): per direction, frames and the slowest/total forward; plus how late the event
    # loop woke a 50 ms timer during the call (a blocked loop delays every frame, both ways).
    stats = {"up": [0, 0.0, 0.0], "down": [0, 0.0, 0.0]}     # frames, max s, sum s
    lag = [0.0]

    async def shovel(src, dst, name):
        reason, code = "", None
        st = stats["up" if name == "device" else "down"]
        while True:                      # not `async for`: it swallows the CLOSE frame and its reason
            msg = await src.receive()
            if msg.type in (aiohttp.WSMsgType.TEXT, aiohttp.WSMsgType.BINARY):
                last[0] = t = loop.time()
                if msg.type == aiohttp.WSMsgType.TEXT:
                    await dst.send_str(msg.data)
                else:
                    await dst.send_bytes(msg.data)
                d = loop.time() - t
                st[0] += 1
                st[1] = max(st[1], d)
                st[2] += d
            elif msg.type == aiohttp.WSMsgType.CLOSE:
                code, reason = msg.data, msg.extra or ""     # from the frame: close_code lags it
                break
            elif msg.type in (aiohttp.WSMsgType.CLOSING, aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR):
                break
        ended.setdefault("by", (name, code if code is not None else src.close_code, reason))

    async def idle():
        while True:
            left = GPTLIVE_IDLE_S - (loop.time() - last[0])
            if left <= 0:
                ended.setdefault("by", ("idle", 1000, "idle"))
                return
            await asyncio.sleep(left)

    async def loop_lag():
        while True:
            t = loop.time()
            await asyncio.sleep(0.05)
            lag[0] = max(lag[0], loop.time() - t - 0.05)

    tasks = [asyncio.ensure_future(shovel(dev_ws, up_ws, "device")),
             asyncio.ensure_future(shovel(up_ws, dev_ws, "arturo")),
             asyncio.ensure_future(idle())]
    lag_task = asyncio.ensure_future(loop_lag())
    try:
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for t in tasks + [lag_task]:
            t.cancel()
        await asyncio.gather(*tasks, lag_task, return_exceptions=True)
        u, dn = stats["up"], stats["down"]     # in finally: a cancelled handler (client gone) still reports
        log.info(f"gptlive: relay up_frames={u[0]} up_send_max_ms={u[1] * 1000:.1f} up_send_sum_ms={u[2] * 1000:.0f} "
                 f"down_frames={dn[0]} down_send_max_ms={dn[1] * 1000:.1f} down_send_sum_ms={dn[2] * 1000:.0f} "
                 f"loop_lag_max_ms={lag[0] * 1000:.0f}")
    who, code, reason = ended.get("by", ("device", None, ""))
    log.info(f"gptlive: session ended by {who} code={code} reason={reason[:60]!r}")
    msg = (reason or "").encode()[:120]
    if _GPTLIVE_STOPPING[0]:
        who, code, msg = "shutdown", 1001, b"gateway restart"
        await dev_ws.close(code=1001, message=msg)
        await up_ws.close(code=1001, message=msg)
    elif who == "idle":
        await up_ws.close(code=1000, message=b"idle")
        await dev_ws.close(code=1000, message=b"idle")
    elif who == "device":
        if code in (None, 1006):
            request["access_outcome"] = "client-gone"
        await up_ws.close(code=_ws_close_code(code, 1001), message=msg)
    else:
        await dev_ws.close(code=_ws_close_code(code, 1011), message=msg)


ARTURO_PTT_VENDOR_URL = os.environ.get("ARTURO_PTT_VENDOR_URL") or (_loopback("ORCHESTRA_ARTURO_PORT", 5071) + "/ptt/vendor")


def _voice_config_headers(request, source_header: str) -> dict:
    """Upstream headers for a voice / voice-engine read or WRITE, built FRESH (a client's own
    headers never pass through): JSON, the source tag, and WHO is calling, the same
    X-Arturo-Principal (+ stamp) an Arturo turn carries (_arturo_principal_headers). Arturo logs
    it as the writing `device` (by and source stay as they were), never the body. Needed since gm
    rulings msg_f3c2cec6 / msg_40832c2d let voice / ptt devices make these fleet-wide writes."""
    return {"Content-Type": "application/json", source_header: "settings",
            **_arturo_principal_headers(request)}


async def handle_arturo_ptt_vendor(request):
    """GET/PUT /arturo/ptt/vendor — runtime voice vendor (spec §4.1). Bearer here, loopback
    upstream; a PUT takes effect on the NEXT conversation, no restart."""
    import aiohttp
    import asyncio
    if not _authorized(request):
        return _json({"ok": False, "error": "unauthorized"}, status=401)
    body = await request.read() if request.method == "PUT" else None
    try:
        async with aiohttp.ClientSession() as s:
            async with s.request(request.method, ARTURO_PTT_VENDOR_URL, data=body,
                                 headers=_voice_config_headers(request, "X-Vendor-Source"),
                                 timeout=aiohttp.ClientTimeout(total=8)) as r:
                out = await r.json(content_type=None)
                return _json(out, status=r.status)
    except asyncio.TimeoutError:
        return _json({"ok": False, "error": "timeout"}, status=504)
    except Exception as e:  # noqa: BLE001
        log.error(f"ptt/vendor forward: upstream unreachable: {e}")
        return _json({"ok": False, "error": "arturo unreachable"}, status=502)


ARTURO_TEXT_BASE = os.environ.get("ARTURO_TEXT_BASE") or (_loopback("ORCHESTRA_ARTURO_PORT", 5071) + "")


def _arturo_principal_headers(request, voice=True) -> dict:
    """Who is calling, for Arturo, built FRESH (a client's own headers never pass through):
    X-Arturo-Principal "fleet" for the fleet bearer (the dashboard's path), "owner:<id>" for a
    paired device holding the `owner` verb, "device:<id>" for any other paired device. "fleet"
    and "owner:<id>" travel with this install's stamp secret (scripts/arturo_stamp.py): Arturo
    believes either only with that secret, so they cannot be forged; "device:<id>" can only ever
    lower what a turn may do. Arturo makes a pairing code only on a "fleet" turn (congruence
    DEC-1791485978471942, A8). No resolved principal = no header, and Arturo then refuses.
    `owner` is a VOICE grant (G1', DEC-1791497888310543): a text turn (voice=False) from an owner
    device is stamped as the device it is."""
    headers = {}
    ran, principal = _resolved_principal(request)
    dev_id = (principal or {}).get("id") if ran else None
    owner = voice and bool(dev_id) and "owner" in ((principal or {}).get("scopes") or ())
    if dev_id == "legacy" or owner:
        from scripts import arturo_stamp
        secret = arturo_stamp.ensure(_data_dir())
        if secret:
            headers["X-Arturo-Principal"] = "fleet" if dev_id == "legacy" else f"owner:{dev_id}"
            headers[arturo_stamp.HEADER] = secret
        elif dev_id != "legacy":
            headers["X-Arturo-Principal"] = f"device:{dev_id}"   # no secret: never more than a device
    elif dev_id:
        headers["X-Arturo-Principal"] = f"device:{dev_id}"
    return headers


def _arturo_upstream_headers(request) -> dict:
    """Upstream headers for an Arturo text turn: JSON plus who is calling (see above)."""
    return {"Content-Type": "application/json", **_arturo_principal_headers(request, voice=False)}


async def handle_arturo_text(request):
    """POST /arturo/text {text, conversation_id} — the Arturo home's TEXT turn (tracks T2/T4).
    Bearer here, loopback upstream (:5071/text), which runs the full tool-enabled turn on
    whichever brain the install has (api key / authed CLI / none) and answers
    {ok, reply_text, conversation_id, brain, tools_called}."""
    import aiohttp
    import asyncio
    if not _authorized(request):
        return _json({"ok": False, "error": "unauthorized"}, status=401)
    body = await request.read()
    try:
        async with aiohttp.ClientSession() as s:
            async with s.post(f"{ARTURO_TEXT_BASE}/text", data=body,
                              headers=_arturo_upstream_headers(request),
                              timeout=aiohttp.ClientTimeout(total=190)) as r:
                out = await r.json(content_type=None)
                return _json(out, status=r.status)
    except asyncio.TimeoutError:
        return _json({"ok": False, "error": "timeout"}, status=504)
    except Exception as e:  # noqa: BLE001
        log.error(f"arturo/text forward: upstream unreachable: {e}")
        return _json({"ok": False, "error": "arturo unreachable"}, status=502)


async def handle_arturo_text_prewarm(request):
    """POST /arturo/text/prewarm — start the conversation's warm CLI before its first message."""
    import aiohttp
    if not _authorized(request):
        return _json({"ok": False, "error": "unauthorized"}, status=401)
    body = await request.read()
    try:
        async with aiohttp.ClientSession() as s:
            async with s.post(f"{ARTURO_TEXT_BASE}/text/prewarm", data=body,
                              headers=_arturo_upstream_headers(request),
                              timeout=aiohttp.ClientTimeout(total=30)) as r:
                return _json(await r.json(content_type=None), status=r.status)
    except Exception as e:  # noqa: BLE001
        log.error(f"arturo/text/prewarm forward: {e}")
        return _json({"ok": False, "error": "arturo unreachable"}, status=502)


async def handle_arturo_text_stream(request):
    """POST /arturo/text/stream — the same turn as /arturo/text, streamed (spec §2.1).

    A passthrough, not a reader: the frames are forwarded as they arrive with no buffering,
    because anything that collects the body here turns a streamed turn back into a whole one.
    """
    import aiohttp
    import asyncio
    from aiohttp import web
    if not _authorized(request):
        return _json({"ok": False, "error": "unauthorized"}, status=401)
    body = await request.read()
    try:
        session = aiohttp.ClientSession()
        upstream = await session.post(
            f"{ARTURO_TEXT_BASE}/text/stream", data=body,
            headers=_arturo_upstream_headers(request),
            timeout=aiohttp.ClientTimeout(total=None, sock_read=190))
    except Exception as e:  # noqa: BLE001
        log.error(f"arturo/text/stream forward: upstream unreachable: {e}")
        return _json({"ok": False, "error": "arturo unreachable"}, status=502)
    if upstream.status != 200 or "text/event-stream" not in (upstream.headers.get("Content-Type") or ""):
        # Validation refusals come back as ordinary JSON; pass them through unchanged.
        try:
            out = await upstream.json(content_type=None)
            return _json(out, status=upstream.status)
        finally:
            upstream.release()
            await session.close()
    response = web.StreamResponse(status=200, headers={
        "Content-Type": "text/event-stream", "Cache-Control": "no-cache",
        "X-Accel-Buffering": "no", "Connection": "keep-alive"})
    await response.prepare(request)
    try:
        async for chunk in upstream.content.iter_any():
            await response.write(chunk)
    except (asyncio.CancelledError, ConnectionResetError):
        # The client went away: closing the upstream kills the CLI behind it (§2.5).
        raise
    finally:
        upstream.release()
        await session.close()
    await response.write_eof()
    return response


async def handle_arturo_threads(request):
    """GET /arturo/threads[?limit=&offset=] and GET /arturo/threads/{id} — G20 passthrough to
    :5071. The thread archive lives with the service, so the web pill, the home and the phone
    read ONE list instead of each keeping a private localStorage conversation."""
    import aiohttp
    from urllib.parse import quote
    if not _authorized(request):
        return _json({"ok": False, "error": "unauthorized"}, status=401)
    cid = request.match_info.get("conversation_id") or ""
    path = f"/threads/{quote(cid, safe='')}" if cid else "/threads"
    params = {k: v for k, v in request.query.items() if k in ("limit", "offset", "turn", "jobs", "facts")}
    # Older pages of a thread: `before` is a turn position, a whole number; anything else is not passed on.
    before = request.query.get("before")
    if isinstance(before, str) and re.fullmatch(r"[0-9]+", before):
        params["before"] = before
    try:
        async with aiohttp.ClientSession() as s:
            # Who is reading: a turn's result goes only to the principal that sent it (DEC-1791518421640932).
            async with s.get(f"{ARTURO_TEXT_BASE}{path}", params=params,
                             headers=_arturo_principal_headers(request, voice=False),
                             timeout=aiohttp.ClientTimeout(total=10)) as r:
                out = await r.json(content_type=None)
                return _json(out, status=r.status)
    except Exception as e:  # noqa: BLE001
        log.error(f"arturo/threads forward: upstream unreachable: {e}")
        return _json({"ok": False, "error": "arturo unreachable"}, status=502)


async def handle_arturo_thread_rename(request):
    """PATCH /arturo/threads/{id} {title} — rename a chat (:5071 validates the title and whose chat it is)."""
    import aiohttp
    from urllib.parse import quote
    if not _authorized(request):
        return _json({"ok": False, "error": "unauthorized"}, status=401)
    cid = request.match_info.get("conversation_id") or ""
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = None
    title = body.get("title") if isinstance(body, dict) else None
    if not isinstance(title, str) or len(title) > 400:
        return _json({"ok": False, "error": "title required"}, status=400)
    try:
        async with aiohttp.ClientSession() as s:
            async with s.patch(f"{ARTURO_TEXT_BASE}/threads/{quote(cid, safe='')}", json={"title": title},
                               headers=_arturo_principal_headers(request, voice=False),
                               timeout=aiohttp.ClientTimeout(total=10)) as r:
                return _json(await r.json(content_type=None), status=r.status)
    except Exception as e:  # noqa: BLE001
        log.error(f"arturo thread rename forward: upstream unreachable: {e}")
        return _json({"ok": False, "error": "arturo unreachable"}, status=502)


async def handle_arturo_thread_delete(request):
    """DELETE /arturo/threads/{id}[?forget_facts=1] — delete a chat and every copy of it (:5071)."""
    import aiohttp
    from urllib.parse import quote
    if not _authorized(request):
        return _json({"ok": False, "error": "unauthorized"}, status=401)
    cid = request.match_info.get("conversation_id") or ""
    params = {"forget_facts": "1"} if request.query.get("forget_facts") == "1" else {}
    by = request.query.get("by") or ""
    if re.fullmatch(r"[A-Za-z0-9@._+-]{1,120}", by):
        params["by"] = by                 # who asked (the dashboard's admin login), for Arturo's delete log
    try:
        async with aiohttp.ClientSession() as s:
            async with s.delete(f"{ARTURO_TEXT_BASE}/threads/{quote(cid, safe='')}", params=params,
                                headers=_arturo_principal_headers(request, voice=False),
                                timeout=aiohttp.ClientTimeout(total=20)) as r:
                return _json(await r.json(content_type=None), status=r.status)
    except Exception as e:  # noqa: BLE001
        log.error(f"arturo thread delete forward: upstream unreachable: {e}")
        return _json({"ok": False, "error": "arturo unreachable"}, status=502)


async def handle_arturo_job_cancel(request):
    """POST /arturo/threads/{id}/jobs/{job_id}/cancel — stop a background job from the job tray (:5071)."""
    import aiohttp
    from urllib.parse import quote
    if not _authorized(request):
        return _json({"ok": False, "error": "unauthorized"}, status=401)
    cid, jid = request.match_info.get("conversation_id") or "", request.match_info.get("job_id") or ""
    if not re.match(r"^job_[0-9a-f]{6,32}$", jid):
        return _json({"ok": False, "error": "bad job id"}, status=400)
    try:
        async with aiohttp.ClientSession() as s:
            async with s.post(f"{ARTURO_TEXT_BASE}/threads/{quote(cid, safe='')}/jobs/{jid}/cancel",
                              headers=_arturo_principal_headers(request, voice=False),
                              timeout=aiohttp.ClientTimeout(total=10)) as r:
                return _json(await r.json(content_type=None), status=r.status)
    except Exception as e:  # noqa: BLE001
        log.error(f"arturo job cancel forward: upstream unreachable: {e}")
        return _json({"ok": False, "error": "arturo unreachable"}, status=502)


async def handle_arturo_card_dismiss(request):
    """POST /arturo/threads/{id}/cards/{card_id}/dismiss — close a choice card in a thread (:5071)."""
    import aiohttp
    from urllib.parse import quote
    if not _authorized(request):
        return _json({"ok": False, "error": "unauthorized"}, status=401)
    cid, card = request.match_info.get("conversation_id") or "", request.match_info.get("card_id") or ""
    if not re.match(r"^[0-9a-f]{8,32}$", card):
        return _json({"ok": False, "error": "bad card id"}, status=400)
    try:
        async with aiohttp.ClientSession() as s:
            async with s.post(f"{ARTURO_TEXT_BASE}/threads/{quote(cid, safe='')}/cards/{card}/dismiss",
                              headers=_arturo_principal_headers(request, voice=False),
                              timeout=aiohttp.ClientTimeout(total=10)) as r:
                return _json(await r.json(content_type=None), status=r.status)
    except Exception as e:  # noqa: BLE001
        log.error(f"arturo card dismiss forward: upstream unreachable: {e}")
        return _json({"ok": False, "error": "arturo unreachable"}, status=502)


async def handle_arturo_health(request):
    """GET /arturo/health — :5071/health passthrough (brain kind/model, voice vs text-only) so
    the home's header chip and the onboarding thread can read the install's state."""
    import aiohttp
    if not _authorized(request):
        return _json({"ok": False, "error": "unauthorized"}, status=401)
    try:
        async with aiohttp.ClientSession() as s:
            # Who is asking: the onboarding thread id goes only to the dashboard (the fleet bearer).
            async with s.get(f"{ARTURO_TEXT_BASE}/health", headers=_arturo_principal_headers(request, voice=False),
                             timeout=aiohttp.ClientTimeout(total=5)) as r:
                out = await r.json(content_type=None)
                return _json(dict(out, ok=True), status=r.status)
    except Exception as e:  # noqa: BLE001
        return _json({"ok": False, "error": "arturo unreachable", "detail": str(e)[:200]}, status=502)


ARTURO_PTT_VOICE_BASE = os.environ.get("ARTURO_PTT_VOICE_BASE") or (_loopback("ORCHESTRA_ARTURO_PORT", 5071) + "")


async def handle_arturo_ptt_voice(request):
    """GET /arturo/ptt/voices, GET/PUT/DELETE /arturo/ptt/voice — the voice picker (contract msg_f5b57c9d).
    Bearer here, loopback upstream; a PUT takes effect on the NEXT conversation via session_settings.voice_id, no
    restart. ?vendor= and ?agent= (an agent's own voice) are the only query passed on."""
    import aiohttp
    import asyncio
    from urllib.parse import urlencode
    if not _authorized(request):
        return _json({"ok": False, "error": "unauthorized"}, status=401)
    if request.path.endswith("/voices"):
        upstream = ARTURO_PTT_VOICE_BASE + "/ptt/voices?" + request.query_string
    else:
        q = {k: request.query[k] for k in ("vendor", "agent") if request.query.get(k)}
        upstream = ARTURO_PTT_VOICE_BASE + "/ptt/voice" + (("?" + urlencode(q)) if q else "")
    body = await request.read() if request.method == "PUT" else None
    try:
        async with aiohttp.ClientSession() as s:
            async with s.request(request.method, upstream, data=body,
                                 headers=_voice_config_headers(request, "X-Voice-Source"),
                                 timeout=aiohttp.ClientTimeout(total=20)) as r:
                out = await r.json(content_type=None)
                return _json(out, status=r.status)
    except asyncio.TimeoutError:
        return _json({"ok": False, "error": "timeout"}, status=504)
    except Exception as e:  # noqa: BLE001
        log.error(f"ptt/voice forward: upstream unreachable: {e}")
        return _json({"ok": False, "error": "arturo unreachable"}, status=502)


ARTURO_AVATAR_BASE = os.environ.get("ARTURO_AVATAR_BASE") or (_loopback("ORCHESTRA_ARTURO_PORT", 5071) + "")


async def handle_arturo_avatar(request):
    """GET /arturo/avatars, GET/PUT/DELETE /arturo/avatar: each agent's saved avatar look. Bearer here,
    loopback upstream (services/arturo/avatar_choice.py validates every value). Only ?agent= is forwarded,
    and the caller is stamped fresh (X-Arturo-Principal) for the audit log, never taken from the client."""
    import aiohttp
    import asyncio
    from urllib.parse import urlencode
    if not _authorized(request):
        return _json({"ok": False, "error": "unauthorized"}, status=401)
    if request.path.endswith("/avatars"):
        upstream = ARTURO_AVATAR_BASE + "/avatars"
    else:
        agent = request.query.get("agent", "")
        upstream = ARTURO_AVATAR_BASE + "/avatar" + (("?" + urlencode({"agent": agent})) if agent else "")
    body = await request.read() if request.method == "PUT" else None
    try:
        async with aiohttp.ClientSession() as s:
            async with s.request(request.method, upstream, data=body,
                                 headers=_voice_config_headers(request, "X-Avatar-Source"),
                                 timeout=aiohttp.ClientTimeout(total=8)) as r:
                out = await r.json(content_type=None)
                return _json(out, status=r.status)
    except asyncio.TimeoutError:
        return _json({"ok": False, "error": "timeout"}, status=504)
    except Exception as e:  # noqa: BLE001
        log.error(f"avatar forward: upstream unreachable: {e}")
        return _json({"ok": False, "error": "arturo unreachable"}, status=502)


async def handle_arturo_assistant_name(request):
    """GET/PUT/DELETE /arturo/assistant/name: what the assistant is called on this install ("Arturo" until
    renamed; the id stays "arturo"). Bearer here, loopback upstream (services/arturo/assistant_name.py
    validates the name), the caller stamped fresh for the audit log, never taken from the client."""
    import aiohttp
    import asyncio
    if not _authorized(request):
        return _json({"ok": False, "error": "unauthorized"}, status=401)
    body = await request.read() if request.method == "PUT" else None
    try:
        async with aiohttp.ClientSession() as s:
            async with s.request(request.method, ARTURO_AVATAR_BASE + "/assistant/name", data=body,
                                 headers=_voice_config_headers(request, "X-Name-Source"),
                                 timeout=aiohttp.ClientTimeout(total=8)) as r:
                out = await r.json(content_type=None)
                return _json(out, status=r.status)
    except asyncio.TimeoutError:
        return _json({"ok": False, "error": "timeout"}, status=504)
    except Exception as e:  # noqa: BLE001
        log.error(f"assistant name forward: upstream unreachable: {e}")
        return _json({"ok": False, "error": "arturo unreachable"}, status=502)


#: The API caps a page cursor at this many characters (chat-transcript.ts); the gateway passes no more.
TRANSCRIPT_CURSOR_MAX = 300
#: audience=user walks back the API's pages until it holds `limit` messages, at most this many pages and this long
#: (gm 2026-12-22: the wrist must not page through screens of folded work one request at a time). Each page asked of
#: the API is this many items: tool-heavy seats hold about one message per hundred items.
TRANSCRIPT_USER_MAX_PAGES = 5
TRANSCRIPT_USER_BUDGET_S = 2.0
TRANSCRIPT_USER_PAGE_ITEMS = 300


def _user_audience_only(body):
    """The page with every item the chat folds away (audience "agent": tool calls and results, thinking, the turns
    mail or a hook opened) left out of items and render_items. has_older and oldest_id stay the API's, so the next
    page is read from the same cursor."""
    if not isinstance(body, dict):
        return body
    out = dict(body)
    for key in ("items", "render_items"):
        if isinstance(body.get(key), list):
            out[key] = [it for it in body[key] if not (isinstance(it, dict) and it.get("audience") == "agent")]
    return out


def _user_pages_merged(pages):
    """Pages read newest first (each already _user_audience_only), as one page in time order: the newest page's
    fields, every page's items and render_items oldest first, and the OLDEST page's has_older + oldest_id, so the next
    request reads from where this walk stopped (nothing skipped, nothing repeated)."""
    out = dict(pages[0])
    for key in ("items", "render_items"):
        if any(isinstance(p.get(key), list) for p in pages):
            out[key] = [it for p in reversed(pages) for it in (p.get(key) if isinstance(p.get(key), list) else [])]
    out["has_older"], out["oldest_id"] = pages[-1].get("has_older"), pages[-1].get("oldest_id")
    return out


async def handle_transcript(request):
    """GET /transcript?agent=&limit=&before=&audience= — thin proxy to the web API's committed
    transcript router (api/src/routes/chat-transcript.ts), so iOS renders the
    SAME chat grammar as web from the funnel without a second implementation.
    before=<oldest_id of the page shown> reads the next older page (the API pages: has_older + oldest_id).
    audience=user answers the conversation only (_user_audience_only), walking back the API's pages until it holds
    `limit` messages, the start of the chat, or TRANSCRIPT_USER_MAX_PAGES / TRANSCRIPT_USER_BUDGET_S, whichever comes
    first; its has_older + oldest_id are where the walk stopped. A short or empty answer with has_older true means the
    cap was hit. Without either parameter, the answer is exactly the API's newest page, as before."""
    import asyncio
    import time as _time
    if not _authorized(request):
        return _json({"ok": False, "error": "unauthorized"}, status=401)
    agent = request.query.get("agent", "").strip()
    if not agent:
        return _json({"ok": False, "error": "agent required"}, status=400)
    try:
        limit = max(1, min(500, int(request.query.get("limit", 120))))
    except (TypeError, ValueError):
        limit = 120
    before = request.query.get("before", "")[:TRANSCRIPT_CURSOR_MAX]
    user_only = request.query.get("audience", "") == "user"
    import aiohttp
    url = f"{API_URL}/api/agents/{agent}/transcript"
    try:
        async with aiohttp.ClientSession() as s:
            if not user_only:
                params = {"limit": str(limit), **({"before": before} if before else {})}
                async with s.get(url, params=params, timeout=aiohttp.ClientTimeout(total=15)) as r:
                    body = await r.json(content_type=None)
                    return _json(body, status=r.status)
            loop = asyncio.get_event_loop()
            deadline = _time.monotonic() + TRANSCRIPT_USER_BUDGET_S
            pages, cursor, n = [], before, 0
            while len(pages) < TRANSCRIPT_USER_MAX_PAGES:
                params = {"limit": str(TRANSCRIPT_USER_PAGE_ITEMS), **({"before": cursor} if cursor else {})}
                left = deadline - _time.monotonic()
                if pages and left <= 0:
                    break
                try:
                    # The first page waits as long as today's proxy; a later one only within the budget.
                    async with s.get(url, params=params,
                                     timeout=aiohttp.ClientTimeout(total=15 if not pages else left)) as r:
                        raw = await r.read()
                        status = r.status
                except (asyncio.TimeoutError, aiohttp.ClientError):
                    if not pages:
                        raise
                    break                       # what was read so far, with its own cursor
                # A full page is large (hundreds of KB): parsed off the event loop.
                try:
                    body = await loop.run_in_executor(None, lambda b=raw: json.loads(b or b"null"))
                except ValueError:
                    if not pages:
                        raise                   # the first page: the 502 it always was
                    break
                if status != 200 or not isinstance(body, dict):
                    if not pages:
                        return _json(body, status=status)
                    break
                if pages and body.get("error"):
                    # The API answers its errors 200 with has_older false (chat-transcript.ts paged()): from a later
                    # page that would read as the start of the chat. The last good page's cursor stands.
                    break
                page = _user_audience_only(body)
                pages.append(page)
                n += len(page.get("items") or [])
                cursor = body.get("oldest_id")
                if n >= limit or not body.get("has_older") or not cursor or body.get("error"):
                    break
            return _json(_user_pages_merged(pages))
    except Exception as e:  # noqa: BLE001 — surface cleanly to the app
        return _json({"ok": False, "error": f"api unreachable: {e}"}, status=502)


# ---------------------------------------------------------------------------
# Arturo voice mode (spec docs/superpowers/specs/2026-08-09-arturo-voice-mode-
# design.md §3): thin bearer-gated reads of the proxy-written per-call JSONs.
# ---------------------------------------------------------------------------

VOICE_CALLS_DIR = ORCH_DIR / "state" / "voice-calls"
# call_id is proxy-generated ("vc_" + token). STRICT allowlist — the id becomes
# a filename, so this is the entire path-traversal defense (no /, ., %, NUL).
# \Z not $ — Python's $ also matches before a trailing newline (%0A smuggling).
_CALL_ID_RE = re.compile(r"^vc_[A-Za-z0-9_-]{4,64}\Z")
VOICE_RATE_N, VOICE_RATE_WINDOW_S = 120, 60      # app polls ~1/s while a call is live
_voice_times: list = []


def _voice_rate_ok() -> bool:
    import time as _time
    now = _time.time()
    _voice_times[:] = [t for t in _voice_times if now - t < VOICE_RATE_WINDOW_S]
    if len(_voice_times) >= VOICE_RATE_N:
        return False
    _voice_times.append(now)
    return True


_RELAY_ALIAS_RE = re.compile(r"^vc_client_([0-9a-f]{12})\Z")


def _relay_call_path(call_id, scan=200):
    """A dashboard call's card names it vc_client_<sha1(conversation id)[:12]> (relay_live_bridge), but the relay
    journals it as vc_<random> with that conversation id inside: find that file. The newest `scan` only."""
    m = _RELAY_ALIAS_RE.match(call_id)
    if not m:
        return None
    try:
        files = sorted(VOICE_CALLS_DIR.glob("vc_*.json"), key=lambda p: p.stat().st_mtime, reverse=True)[:scan]
    except OSError:
        return None
    for p in files:
        try:
            conv = json.loads(p.read_text()).get("conv_id") or ""
        except (OSError, ValueError, AttributeError):
            continue
        if conv and hashlib.sha1(conv.encode()).hexdigest()[:12] == m.group(1):
            return p
    return None


async def handle_voice_call(request):
    """GET /voice-call?call_id= -> one per-call transcript JSON (pill caption,
    live-turns zone, work-view). Read-only; the proxy owns all writes."""
    if not _authorized(request):
        return _json({"ok": False, "error": "unauthorized"}, status=401)
    if not _voice_rate_ok():
        return _json({"ok": False, "error": "rate limited"}, status=429)
    call_id = request.query.get("call_id", "").strip()
    if not _CALL_ID_RE.match(call_id):
        return _json({"ok": False, "error": "invalid call_id"}, status=400)
    path = VOICE_CALLS_DIR / f"{call_id}.json"
    if not path.exists():
        path = _relay_call_path(call_id) or path
    try:
        call = json.loads(path.read_text())
    except FileNotFoundError:
        return _json({"ok": False, "error": "not found"}, status=404)
    except (OSError, ValueError):
        # mid-write race on a live turn append -> tell the poller to just retry
        return _json({"ok": False, "error": "transient read failure"}, status=503)
    if not isinstance(call, dict):
        return _json({"ok": False, "error": "malformed call file"}, status=502)
    return _json({"ok": True, "call": call})


async def handle_active_voice_call(request):
    """GET /active-voice-call -> the single most-recently-appended status=='live' call, FULL turns;
    404 if none. BUG1 joint fix (build-164): the EL voice client can't map its ElevenLabs conv_id to
    the server vc_ journal, so it polls the wrong id and never sees role==tool turns. Arturo is
    single-user (the operator) -> exactly one live call, so the client fetches THE active call by identity.
    Reuses _live_voice_call's newest-live + crash-leftover stale-guard (via _select_newest_live) for
    determinism when >1 is live. Read-only; the proxy owns all writes."""
    if not _authorized(request):
        return _json({"ok": False, "error": "unauthorized"}, status=401)
    if not _voice_rate_ok():
        return _json({"ok": False, "error": "rate limited"}, status=429)
    live = _live_voice_call()
    call_id = (live or {}).get("call_id") or ""
    if not _CALL_ID_RE.match(call_id):
        return _json({"ok": False, "error": "no active voice call"}, status=404)
    path = VOICE_CALLS_DIR / f"{call_id}.json"
    try:
        call = json.loads(path.read_text())
    except FileNotFoundError:
        return _json({"ok": False, "error": "no active voice call"}, status=404)
    except (OSError, ValueError):
        # mid-write race on a live turn append -> tell the poller to just retry
        return _json({"ok": False, "error": "transient read failure"}, status=503)
    if not isinstance(call, dict):
        return _json({"ok": False, "error": "malformed call file"}, status=502)
    return _json({"ok": True, "call": call})


async def handle_voice_calls(request):
    """GET /voice-calls?active=1 -> id/status/started_at index (reconnect-on-
    relaunch). Lists metadata only — full turns come from /voice-call."""
    if not _authorized(request):
        return _json({"ok": False, "error": "unauthorized"}, status=401)
    if not _voice_rate_ok():
        return _json({"ok": False, "error": "rate limited"}, status=429)
    active_only = request.query.get("active") in ("1", "true")
    out = []
    try:
        files = sorted(VOICE_CALLS_DIR.glob("vc_*.json"),
                       key=lambda p: p.stat().st_mtime, reverse=True)[:50]
    except OSError:
        files = []
    for p in files:
        if not _CALL_ID_RE.match(p.stem):
            continue                      # ignore junk that snuck into the dir
        try:
            c = json.loads(p.read_text())
        except (OSError, ValueError):
            continue
        if not isinstance(c, dict):
            continue
        status = c.get("status")
        if active_only and status != "live":
            continue
        out.append({"call_id": c.get("call_id") or p.stem, "status": status,
                    "started_at": c.get("started_at"), "page": c.get("page"),
                    "turns": len(c.get("turns") or [])})
    return _json({"ok": True, "calls": out})


# --- Push registration (iPhone / iPad / Watch) --------------------------------------------
# The app registers its APNs token here; whatever sends pushes reads the store's live() list.
# `push.delivery` in /gateway/capabilities tells the app whether registering is worth it, and
# the app keeps polling either way: a dropped push is silent, so push is never the only channel.

PUSH_DELIVERIES = ("direct", "relay", "none")


def _push_ready() -> bool:
    """Direct delivery with a usable key: what /push/send needs to send anything (cfg.problem() is None)."""
    try:
        from scripts.apns_sender import load_config
        cfg = load_config()
        return cfg.delivery == "direct" and cfg.problem() is None
    except Exception:  # noqa: BLE001 -- an unreadable config cannot push
        return False


def _push_delivery() -> str:
    """How this install delivers pushes: "direct" (it holds an APNs key for the app's topics),
    "relay" (it forwards through a push relay) or "none". ORCHESTRA_PUSH_DELIVERY, else `[push] delivery`
    in orchestra.toml (scripts/apns_sender.load_config, the file every sender reads); an unset or unknown
    value is "none", so an install never claims a channel it was not given."""
    from scripts.apns_sender import load_config
    return load_config().delivery


def _push_bundle_ids():
    from scripts.push_tokens import allowed_bundle_ids
    return allowed_bundle_ids()


def _push_store():
    from pathlib import Path as _P
    from scripts.push_tokens import PushTokenStore
    base = os.environ.get("ORCHESTRA_DIR") or str(_P.home() / ".orchestra")
    return PushTokenStore(_P(base) / "state" / "push-tokens.json")


def _legacy_push_principal() -> str | None:
    """The fleet bearer's push principal: "legacy:" + a short fingerprint of the CURRENT bearer.
    Rotating the bearer changes it, so tokens registered under the old one count as dead
    (push_tokens rule 4) and a lost phone stops receiving pushes. None if no bearer is set."""
    from scripts.push_tokens import legacy_principal
    tok = gateway_token()
    return legacy_principal(tok) if tok else None


def _push_principal_id(request):
    _, principal = _resolved_principal(request)
    if principal is None:
        principal = resolve_principal(request)
    pid = (principal or {}).get("id")
    if pid == "legacy":
        return _legacy_push_principal()
    return pid


_DEVICE_ID_RE = re.compile(r"^[0-9a-f]{8,64}$")


def _push_owner_state(principal_id) -> str:
    """ALIVE / DEAD / UNKNOWN for a push token's owner, on POSITIVE evidence only.
    DEAD means we read the record and it says revoked, or `orchestra rotate-fleet-token`
    recorded that fleet bearer as retired. A fleet fingerprint that merely differs from the
    bearer THIS process reads (another HOME, another token file) is UNKNOWN, not a rotation.
    Anything we could not read is UNKNOWN: not sent to, and never pruned."""
    from scripts.push_tokens import ALIVE, DEAD, UNKNOWN, LEGACY_PREFIX
    pid = str(principal_id or "")
    if pid.startswith(LEGACY_PREFIX):
        if pid == _legacy_push_principal():
            return ALIVE
        return DEAD if pid in _push_store().retired_fingerprints() else UNKNOWN
    if not _DEVICE_ID_RE.match(pid):
        return UNKNOWN
    try:
        rec = json.loads((_device_store().dir / f"{pid}.json").read_text())
    except (OSError, ValueError):
        return UNKNOWN
    if not isinstance(rec, dict):
        return UNKNOWN
    return DEAD if rec.get("revoked_at") else ALIVE


async def handle_push_token_put(request):
    """PUT /push/token {token, platform, bundle_id, env, rev} -> {ok, registered, delivery}.

    Bound to the CALLER: the token is filed under its principal, never under an id from the
    body. `rev` is ms since epoch and must grow on every PUT and DELETE. `registered: false`
    comes with `reason`: "stale_rev" (a newer request is on file), "forgotten" (a Forget at or
    after this rev) or "owned" (another paired device holds this token; Forget it there, with
    its bearer, before discarding that bearer)."""
    import asyncio
    from scripts.push_tokens import PushTokenError, validate_registration
    pid = _push_principal_id(request)
    if not pid:
        return _json({"ok": False, "error": "unauthorized"}, status=401)
    try:
        data = await request.json()
    except Exception:
        return _json({"ok": False, "error": "bad json"}, status=400)
    try:
        fields = validate_registration(data)
    except PushTokenError as e:
        return _json({"ok": False, "error": str(e)}, status=400)
    try:
        refused = await asyncio.to_thread(_push_store().register, pid, fields, _push_owner_state)
    except OSError as e:
        log.warning(f"push/token: store write failed: {e}")
        return _json({"ok": False, "error": "could not store the token"}, status=500)
    body = {"ok": True, "registered": refused is None, "delivery": _push_delivery()}
    if refused:
        body["reason"] = refused
    return _json(body)


async def handle_push_token_delete(request):
    """DELETE /push/token {token, rev} -> {ok, removed}. Forget.

    Removes only the caller's own token, and only when `rev` is at least the stored one: an
    APNs token survives Forget-then-pair-again (it belongs to the app install), so a late
    Forget must not unregister the device that re-paired since. The Forget is remembered, so a
    delayed older PUT cannot bring the token back. Idempotent: an unknown token, someone
    else's token or a stale rev is `removed: false`, not an error."""
    import asyncio
    from scripts.push_tokens import PushTokenError
    pid = _push_principal_id(request)
    if not pid:
        return _json({"ok": False, "error": "unauthorized"}, status=401)
    try:
        data = await request.json()
    except Exception:
        return _json({"ok": False, "error": "bad json"}, status=400)
    if not isinstance(data, dict):
        return _json({"ok": False, "error": "body must be a JSON object"}, status=400)
    try:
        removed = await asyncio.to_thread(_push_store().remove, pid, data.get("token"), data.get("rev"))
    except PushTokenError as e:
        return _json({"ok": False, "error": str(e)}, status=400)
    except OSError as e:
        log.warning(f"push/token: store write failed: {e}")
        return _json({"ok": False, "error": "could not update the store"}, status=500)
    return _json({"ok": True, "removed": removed})


def push_targets() -> list[dict]:
    """The push tokens to send to, for a sender: owners positively alive. Tokens of a revoked
    device or a rotated fleet bearer are pruned; an owner we cannot read is skipped, never
    pruned (push_tokens rule 4)."""
    return _push_store().live(_push_owner_state)


# The APNs sender's state, one per gateway (scripts/apns_sender.py): the provider token (Apple refuses a new one
# more often than every 20 minutes, so it is minted here once, not per caller), the HTTP/2 connections and the
# burst count. Rebuilt when the key, key id or team changes.
_APNS = {"cfg": None, "provider": None, "post": None, "cap": None, "seams": False}
_APNS_LOCK = _threading.Lock()


def _apns_reset(provider=None, post=None):
    """Drop the sender's state; tests hand in a provider token and a transport (the seams stay until reset)."""
    import scripts.apns_sender as A
    with _APNS_LOCK:
        seams = provider is not None or post is not None
        _APNS.update(cfg=None, provider=provider, post=post, cap=A.BurstCap(), seams=seams)


def _apns_state(cfg):
    """(provider token, transport, burst cap) for this config, as a snapshot: a config change replaces them for the
    NEXT send. The old transport is not closed here, since another thread may still be sending on it; it is dropped
    and closed by the garbage collector."""
    import scripts.apns_sender as A
    with _APNS_LOCK:
        if _APNS["cap"] is None:
            _APNS["cap"] = A.BurstCap()
        if not _APNS["seams"] and _APNS["cfg"] != cfg:
            _APNS.update(cfg=cfg, provider=A.ProviderToken(cfg), post=A.Http2Post())
        return _APNS["provider"], _APNS["post"], _APNS["cap"]


def _push_send_blocking(card: dict, cfg) -> dict:
    import scripts.apns_sender as A
    provider, post, cap = _apns_state(cfg)
    targets = A.choose_targets(push_targets())
    if not targets:
        return {"ok": True, "sent": 0, "failed": 0, "reason": "no_tokens", "results": []}
    unregister = _push_store().remove_unregistered
    with _APNS_LOCK:
        verdict = cap.decide()
        overflow = cap.overflow
    if verdict == "alert":
        got = A.send_card(card, targets, provider=provider, post=post, unregister=unregister)
    else:
        got = A.send_payload(A.summary_payload(overflow, quiet=verdict == "summary_quiet"), A.SUMMARY_COLLAPSE_ID,
                             targets, provider=provider, post=post, unregister=unregister)
        if got["sent"] >= 1:
            got["coalesced"] = True       # the summary on the device stands for this card
        else:
            with _APNS_LOCK:
                cap.summary_failed()      # nothing arrived: the next summary sounds, and this card falls to ntfy
    got["ok"] = True
    # What the push carried rides the line (gm 12-03); a burst summary carries no category (null).
    log.info("push/send " + json.dumps({"card": card["id"], "kind": card["kind"], "verdict": verdict,
                                        "category": got.get("category"),
                                        "options": got.get("options", 0), "free_text": got.get("free_text"),
                                        "fallback": got.get("fallback"),
                                        "sent": got["sent"], "failed": got["failed"], "results": got["results"]}))
    return got


def _perm_push_card(session, perm_key=None):
    """The push card for the permission prompt on `session` NOW, or None. Read from the screen, never the body: a
    caller can only make a prompt that is up buzz. None when there is no permission prompt, no device may answer it
    (_terminal_only), or `perm_key` ("<digest>:<n>") names an instance that is no longer the one up."""
    import scripts.apns_sender as A
    try:
        st = _agent_status().get_agent_status(session)
    except Exception as e:  # noqa: BLE001 -- an unreadable screen is "nothing up" (409), never a 500
        log.warning(f"push/send: perm read failed for {session}: {type(e).__name__}")
        return None
    menu = st.get("pending_menu") if isinstance(st, dict) else None
    if not isinstance(menu, dict) or menu.get("kind") != "permission" or _terminal_only(menu):
        return None
    # Read-only: a push request is not a sighting. Stamping here bumped the instance number under the notifier,
    # which then saw a new prompt and sent a second Telegram line (r3 SF-1). The ledger copy gives the id a poll
    # would serve; the check is on the prompt (digest), not on n.
    with _INSTANCE_LEDGER_LOCK:
        led = json.loads(json.dumps(_load_instance_ledger()))
    n, digest = _stamp_instance(session, menu, ledger=led, persist=False)
    if perm_key is not None and str(perm_key).split(":")[0] != digest:
        return None
    return A.card_from_permission({"id": f"perm:{session}:{digest}:{n}", "from_agent": session,
                                   "question": menu.get("question") or "", "menu": {"context": menu.get("context")}})


async def handle_push_send(request):
    """POST /push/send {card_id} | {qnr_id} -> {ok, sent, failed, coalesced?, results}. APNs for one PENDING card.

    The card's words come from the ledger, never from the body: a caller can only make a waiting card buzz. 409
    `reason` when this install cannot send ("delivery_not_direct", "key_unreadable", "key_mode", "key_id_missing",
    "team_id_missing") or the card is not pending ("not_pending"). `sent: 0` with `reason: "no_tokens"` when no
    device has registered. Past three alerts a minute, one summary push stands for the rest (`coalesced: true`, only
    when the summary reached a device).
    The caller (approval_notify) stamps the card notified only when something was sent."""
    import asyncio
    import scripts.apns_sender as A
    try:
        data = await request.json()
    except Exception:
        return _json({"ok": False, "error": "bad json"}, status=400)
    if not isinstance(data, dict) or not (data.get("card_id") or data.get("qnr_id") or data.get("perm_session")):
        return _json({"ok": False, "error": "card_id, qnr_id or perm_session is required"}, status=400)
    cfg = A.load_config()
    problem = cfg.problem()
    if problem:
        return _json({"ok": False, "reason": problem}, status=409)
    if data.get("perm_session"):
        card = await asyncio.to_thread(_perm_push_card, str(data["perm_session"]), data.get("perm_key"))
    elif data.get("card_id"):
        row = ApprovalStore().get(str(data["card_id"]))
        card = A.card_from_approval(row) if row and row.get("status") == "pending" else None
    else:
        row = QuestionnaireStore().get(str(data["qnr_id"]))
        card = A.card_from_questionnaire(row) if row and row.get("status") == "pending" else None
    if card is None:
        return _json({"ok": False, "reason": "not_pending"}, status=409)
    try:
        got = await asyncio.to_thread(_push_send_blocking, card, cfg)
    except Exception as e:  # noqa: BLE001 — a sender fault is a failed send, never a crash of the gateway
        log.warning(f"push/send: {card['id']} failed: {type(e).__name__}")
        return _json({"ok": False, "reason": "send_error"}, status=502)
    return _json(got)


async def handle_presence(request):
    """POST /presence {viewing: "<agent>"|null} — the app reports which agent
    the operator is looking at RIGHT NOW (web detail view / iOS foregrounded agent), or
    null when he leaves the view. Writes the flat focus signal
    state/operator-presence.json {"viewing","viewed_at"} that park-idle.py already
    consumes (operator_viewing_agent, 8b view-protection) — the app-emit side that was
    the missing dependency. Also the trigger the client uses to scope its fast
    single-pane poll (/agent-screen) to the ONE viewed agent, so typing/interrupt
    status flips within ~1s WITHOUT a fleet-wide fast loop.

    MERGE, never overwrite: operator-presence.json also carries telegram-written keys
    (status/last_telegram_message); we only set/clear viewing+viewed_at."""
    import json as _json_mod, tempfile, os as _os
    from datetime import datetime as _dt, timezone as _tz
    if not _authorized(request):
        return _json({"ok": False, "error": "unauthorized"}, status=401)
    try:
        data = await request.json()
    except Exception:
        return _json({"ok": False, "error": "bad json"}, status=400)
    if not isinstance(data, dict):
        return _json({"ok": False, "error": "bad json"}, status=400)
    if data.get("foreground") is True:
        # The away card's "since I last opened any screen" signal (RFC 0002 §5.3): its own file, keyed by the
        # device token's id, else surface + the client's own id (the web dashboard carries no device token).
        # Stored: label, surface, time. Debounced in away.record_presence. A foreground report NEVER touches
        # the viewing focus, even if the body also carries "viewing": focus is its own report.
        import asyncio
        import away as AW
        _, principal = _resolved_principal(request)
        dev_id = (principal or {}).get("id")
        surface = str(data.get("surface") or request.headers.get("X-Surface") or "")[:16] or None
        if dev_id and dev_id != "legacy":
            key, label = f"device:{dev_id}", (principal or {}).get("label") or data.get("label")
        else:
            client_id = str(data.get("client_id") or "").strip()[:64]
            if not client_id:
                # Without a device token the client's own id is the only key; pooling every such client under
                # one key would make one browser's report stand for all of them.
                return _json({"ok": False, "error": "client_id required without a device token"}, status=400)
            key, label = f"{surface or 'unknown'}:{client_id}", data.get("label")
        try:
            await asyncio.get_event_loop().run_in_executor(
                None, lambda: AW.record_presence(ORCH_DIR, key, label=label, surface=surface))
        except OSError as e:
            return _json({"ok": False, "error": f"write failed: {e}"}, status=500)
        return _json({"ok": True})
    if "viewing" not in data:
        # A body without "viewing" says nothing about focus: leave it as it is. It used to CLEAR the stored
        # focus, so any other presence report would unprotect the agent being watched from park-idle.
        return _json({"ok": True})
    viewing = data.get("viewing")
    if viewing is not None:
        viewing = str(viewing)[:200].strip() or None
    path = ORCH_DIR / "state" / "operator-presence.json"
    try:
        cur = _json_mod.loads(path.read_text())
        if not isinstance(cur, dict):
            cur = {}
    except (OSError, ValueError):
        cur = {}
    now_iso = _dt.now(_tz.utc).isoformat()
    if viewing:
        cur["viewing"] = viewing
        cur["viewed_at"] = now_iso
    else:
        cur.pop("viewing", None)   # leaving the view -> clear focus (park-idle fails open)
        cur.pop("viewed_at", None)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=str(path.parent), suffix=".tmp")
        with _os.fdopen(fd, "w") as f:
            f.write(_json_mod.dumps(cur))
        _os.replace(tmp, str(path))
    except OSError as e:
        return _json({"ok": False, "error": f"write failed: {e}"}, status=500)
    return _json({"ok": True, "viewing": cur.get("viewing")})


VOICE_THREAD_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,80}\Z")


def _call_privacy(conv_id, call_id, started_at=None, said_private=False):
    """'private' / 'ordinary' / 'unknown' for a call (services/arturo/private_scope.py): the page's own word, else the
    id-only marker. Blocking (a file read, a bounded lock on a corrupt marker): call it off the event loop. Anything
    that fails reads 'unknown' (held, never sent), never ordinary; a tree without the module has no private calls."""
    if said_private:
        return "private"
    try:
        from services.arturo import private_scope
    except ImportError:
        return "ordinary"
    try:
        ids = [i for i in (conv_id, call_id) if isinstance(i, str) and i]
        if conv_id:
            ids.append(private_scope.journal_id(conv_id))
        return private_scope.call_state(ids, started=started_at)
    except Exception as e:  # noqa: BLE001
        log.error(f"private status of {call_id}: unreadable ({type(e).__name__}): treated as UNKNOWN")
        return "unknown"


def _mark_call_private(conv_id, call_id):
    """Record a call the page called private in the shared marker (ids only), for the processes that only read it.
    Blocking: off the event loop."""
    try:
        from services.arturo import private_scope
    except ImportError:
        return                                   # a tree without the module has no marker to write
    try:
        ids = [i for i in (conv_id, call_id) if isinstance(i, str) and i]
        private_scope.mark_calls_sure(ids, "client", log)
    except Exception as e:  # noqa: BLE001
        log.error(f"private mark of {call_id} failed: {type(e).__name__}")


async def handle_voice_call_ended(request):
    """POST /voice-call-ended — iOS posts the authoritative transcript the moment
    the operator ends the call.  Kills the 120s-silence guessing window.
    Journal written here is client-authoritative: status ended, source client."""
    import asyncio
    import hashlib, time as _time
    if not _authorized(request):
        return _json({"ok": False, "error": "unauthorized"}, status=401)
    try:
        data = await request.json()
    except Exception:
        return _json({"ok": False, "error": "bad json"}, status=400)

    # --- required fields ---
    started_at = data.get("started_at")
    if not isinstance(started_at, (int, float)) or started_at <= 0:
        return _json({"ok": False, "error": "started_at required (epoch float > 0)"}, status=400)
    turns_raw = data.get("turns")
    if not isinstance(turns_raw, list):
        return _json({"ok": False, "error": "turns must be a list"}, status=400)

    # --- optional fields ---
    ended_at = data.get("ended_at")
    if not isinstance(ended_at, (int, float)):
        ended_at = _time.time()
    conv_id = data.get("conv_id")
    if conv_id is not None:
        conv_id = str(conv_id)[:200]
        from services.arturo.call_journal import is_probe_call
        if is_probe_call(conv_id):
            # a tagged test claim: no journal, no finalize, no notice or card the owner would see
            return _json({"ok": True, "probe": True, "call_id": None})
    # The Arturo thread the call was started from (the dashboard's native engine): the proxy's finalize writes the
    # call's card there. Optional; a malformed one is IGNORED, never a 400 (iOS/watch post here too).
    thread_id = data.get("thread_id")
    if not (isinstance(thread_id, str) and VOICE_THREAD_ID_RE.match(thread_id)):
        thread_id = None

    # --- call_id ---
    if conv_id:
        call_id = "vc_client_" + hashlib.sha1(conv_id.encode()).hexdigest()[:12]
    else:
        call_id = "vc_client_" + hashlib.sha1(str(float(started_at)).encode()).hexdigest()[:12]

    # --- sanitize turns (cap 200) ---
    sanitized = []
    for raw in turns_raw[:200]:
        if not isinstance(raw, dict):
            continue
        role = raw.get("role")
        if role == "agent":
            role = "arturo"
        elif role != "user" and role != "arturo":
            role = "user"
        text = str(raw.get("text") or "")[:2000]
        ts = raw.get("ts")
        if not isinstance(ts, (int, float)):
            ts = None
        sanitized.append({"role": role, "text": text, "ts": ts})

    # --- build journal ---
    journal = {
        "call_id": call_id,
        "started_at": float(started_at),
        "ended_at": float(ended_at),
        "page": "client",
        "status": "ended",
        "source": "client",
        "turns": sanitized,
        "summary": f"Client transcript: {len(sanitized)} turns.",
    }
    # Voice latency (measurement only): when the server got this post, and the phone's own playback stamps (tap_at,
    # greeting_played_at, first_audio_at[], posted_at, engine), so tap -> first audio can be split across phone,
    # gateway and native and the phone's clock offset worked out. Numbers, lists of numbers and a short engine
    # name only; anything else is dropped, never a 400.
    import time as _time
    journal["received_at"] = _time.time()
    _pb = data.get("playback")
    if isinstance(_pb, dict):
        def _num(x):
            return isinstance(x, (int, float)) and not isinstance(x, bool)
        kept = {}
        for k, v in list(_pb.items())[:20]:
            if not isinstance(k, str) or len(k) > 40:
                continue
            if _num(v) or (isinstance(v, list) and len(v) <= 50 and all(_num(x) for x in v)):
                kept[k] = v
            elif k == "engine" and isinstance(v, str) and len(v) <= 40:
                kept[k] = v
        if kept:
            journal["playback"] = kept
    if conv_id:
        journal["conv_id"] = conv_id
    if thread_id:
        journal["thread_id"] = thread_id
        # who posted it, built fresh like an Arturo turn's X-Arturo-Principal: Arturo files the call card
        # under it and refuses a thread this caller may not write to (a device writes only its own threads)
        journal["thread_principal"] = _arturo_principal_headers(request).get("X-Arturo-Principal")

    # --- a private call (services/arturo/private_scope.py) leaves no words here ---
    # Private on any of: the page said so (`private: true`, the widget inside a private app), or the id-only marker
    # holds the call (the live bridge or the native server marked it). Private: the journal keeps ids, times and a
    # turn count, never a turn, and the page's sidecar for the call goes. Status UNKNOWN (the marker cannot be read
    # now): the turns are kept but HELD (private_hold) - the proxy's sweeper and this file's fallback never send a
    # held journal, and the proxy finishes it once the marker reads.
    privacy = await asyncio.to_thread(_call_privacy, conv_id, call_id, float(started_at), data.get("private") is True)
    if privacy == "private":
        if data.get("private") is True:
            # the other processes (the relay's late shard, the ElevenLabs webhook) learn it from the marker
            await asyncio.to_thread(_mark_call_private, conv_id, call_id)
        journal = {k: journal[k] for k in ("call_id", "started_at", "ended_at", "page", "status", "source",
                                           "received_at", "playback", "conv_id") if k in journal}
        journal.update(private=True, turn_count=len(sanitized), summary="Private call.")
        try:
            (VOICE_CALLS_DIR / f"{call_id}.surface.jsonl").unlink()
        except OSError:
            pass
    elif privacy == "unknown":
        journal["private_hold"] = True
        log.error(f"voice-call-ended {call_id}: private status UNKNOWN (marker unreadable): journal held")

    # --- atomic write (idempotent: same call_id → overwrite is fine) ---
    VOICE_CALLS_DIR.mkdir(parents=True, exist_ok=True)
    dest = VOICE_CALLS_DIR / f"{call_id}.json"
    tmp = dest.with_suffix(".tmp")
    tmp.write_text(json.dumps(journal, indent=1))
    os.replace(tmp, dest)

    # --- trigger swap (jarvis-v5 seam): the client journal IS the end-of-call
    # signal — notify the Arturo proxy to finalize NOW instead of waiting for
    # its 120s-idle watchdog (~2.5 min the operator-felt lag + orphaned server shards).
    # If the proxy is down or fails, immediately fall back to direct gateway injection.
    notified = False
    try:
        notified = await _notify_arturo_finalize(conv_id, call_id)
    except Exception as _ne:
        log.warning(f"notify_arturo_finalize failed ({call_id}): {_ne}")
    
    if not notified and privacy == "ordinary":
        try:
            await _fallback_direct_inject_voice_call(call_id)
        except Exception as _fe:
            log.error(f"fallback direct inject failed ({call_id}): {_fe}")

    return _json({"ok": True, "call_id": call_id})


ARTURO_FINALIZE_URL = _loopback("ORCHESTRA_ARTURO_PORT", 5071) + "/finalize-call"


async def _notify_arturo_finalize(conv_id, call_id):
    """Fire the proxy's loopback finalize hop (contract: {conv_id, call_id},
    best-effort, 3s cap). Loopback trust boundary — no bearer."""
    import aiohttp
    timeout = aiohttp.ClientTimeout(total=3)
    async with aiohttp.ClientSession(timeout=timeout) as s:
        async with s.post(ARTURO_FINALIZE_URL,
                          json={"conv_id": conv_id, "call_id": call_id}) as resp:
            return resp.status == 200


async def _fallback_direct_inject_voice_call(call_id):
    """Direct gateway fallback to inject full transcript & journal into VOICE_BRAIN_SESSION
    if arturo-proxy (:5071) is unreachable."""
    import asyncio
    loop = asyncio.get_running_loop()
    def _do():
        try:
            from services.arturo import endcall as _endcall
            dest = VOICE_CALLS_DIR / f"{call_id}.json"
            if not dest.exists():
                return
            d = json.loads(dest.read_text())
            if d.get("gm_injected") or d.get("gm_inject_suppressed"):
                return
            # A private call, or one whose status cannot be read now, never reaches gm from here (private_scope.py):
            # only a call the marker says is ordinary is sent.
            if d.get("private") or d.get("private_hold"):
                return
            if _call_privacy(d.get("conv_id"), call_id, d.get("started_at")) != "ordinary":
                log.info(f"fallback_direct_inject_voice_call: {call_id} is not known to be ordinary: not sent")
                return
            turns = d.get("turns") or []
            summary = d.get("summary") or f"Client transcript: {len(turns)} turns."
            marker = _endcall.build_marker(call_id, str(dest.resolve()))
            transcript = _endcall.build_full_transcript(turns)
            target_session = os.environ.get("VOICE_BRAIN_SESSION", "gm")
            ok, _ = _endcall.inject_to_gm(target_session, summary, marker, transcript=transcript)
            if ok:
                d["gm_injected"] = True
                dest.write_text(json.dumps(d, indent=1))
                log.info(f"fallback_direct_inject_voice_call: injected {call_id} to {target_session}")
        except Exception as e:
            log.error(f"fallback_direct_inject_voice_call error ({call_id}): {e}")
    await loop.run_in_executor(None, _do)


# ---------------------------------------------------------------------------
# §B OPTIONS-ANSWER: POST /agent-key — send a digit (1-9) into a pending menu.
# v1 keys: digits ONLY. Every other key (escape/tab/enter/arrows) -> 403.
# The hazardous-key policy table remains agent-state-truth's future build;
# this handler intentionally punts on non-digit keys until that ships.
# ---------------------------------------------------------------------------

ALLOWED_AGENT_KEYS = set("123456789")


def _menu_answer_log():
    return Path(os.environ.get("MENU_ANSWER_LOG") or (ORCH_DIR / "state" / "menu-answers.jsonl"))


MENU_ANSWER_LOG_MAX_BYTES = 2_000_000


def _web_actor(request, device):
    """The dashboard's API is answering: the fleet bearer (no paired device) with X-Actor operator:web[:<user>].
    Only the fleet bearer may say so; a paired device is its own principal and never "web"."""
    try:
        _cls, _name = _parse_actor(request)
    except Exception:  # noqa: BLE001 -- no actor -> not the API
        return False
    return device is None and _cls == "operator" and (_name or "").split(":", 1)[0] == "web"


def _record_menu_answer(request, session, menu, *, option_n=None, dismissed=False, text=None, note=None,
                        note_seen=None):
    """Append one line per answered or dismissed in-agent menu: what was asked and what was chosen.
    A live menu leaves no line in the agent's transcript, so without this the conversation forgets the
    question once it is answered; the dashboard reads this back as a lasting line in the chat
    (GET /api/agents/:id/decisions). Best-effort: the answer has already landed when this runs."""
    try:
        opt = next((o for o in (menu.get("options") or [])
                    if isinstance(o, dict) and str(o.get("n")) == str(option_n)), None) if option_n else None
        _cls, _name = _parse_actor(request)
        device = _answer_device(request)
        # The dashboard's API answers as the fleet bearer and names the person: X-Actor operator:web:<user>. Only
        # the fleet bearer may say so (a paired device is its own principal), and it is "web", never a device.
        web = device is None and _cls == "operator" and (_name or "").split(":", 1)[0] == "web"
        web_user = (_name.split(":", 1)[1].strip()[:48] or None) if web and ":" in _name else None
        from datetime import datetime as _dt, timezone as _tz
        row = {"session": session, "at": _dt.now(_tz.utc).isoformat(),
               "kind": menu.get("kind"), "question": (menu.get("question") or "")[:500],
               "dismissed": bool(dismissed), "option_n": option_n,
               "label": (opt or {}).get("label"), "text": (text or "")[:500] or None,
               "note": (note or "")[:500] or None,          # a pick's note (its notes field), additive
               # whether that note was read on screen before Enter (False: the pick landed, the note is unconfirmed);
               # None when the answer carried no note. Additive, like "note".
               "note_seen": bool(note_seen) if note else None,
               # An agent answering (X-Actor interactive/automation:<name>) is named; so is the person the API names.
               "by": _name if _cls in ("interactive", "automation") and _name else web_user,
               # Which device answered, from the principal (never the body); None = the fleet bearer (the
               # dashboard through the API, or an agent).
               "device": device,
               "surface": "web" if web else None}
        try:
            import answer_telemetry
            answer_telemetry.log_menu_answer(row)
        except Exception as _te:  # noqa: BLE001
            print(f"[watch_gateway] answer_telemetry menu answer failed ({session}): {_te}", file=sys.stderr)
        path = _menu_answer_log()
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists() and path.stat().st_size > MENU_ANSWER_LOG_MAX_BYTES:
            keep = path.read_text(errors="replace").splitlines()[-2000:]       # bounded: newest kept
            path.write_text("\n".join(keep) + "\n")
        with path.open("a") as f:
            f.write(json.dumps(row) + "\n")
    except Exception as e:  # noqa: BLE001 — never fails an answer that already landed
        print(f"[watch_gateway] menu answer record failed ({session}): {e}", file=sys.stderr)


async def handle_agent_key(request):
    """POST /agent-key {session, key, confirm?: bool}
    Two-phase digit-into-menu: confirm absent/false -> 428 needs_confirm;
    confirm true + menu present -> tmux send-keys the digit (no Enter —
    Claude Code menus commit on digit). A multi-select (checkbox) menu does not: 423 multi_select."""
    if not _authorized(request):
        return _json({"ok": False, "error": "unauthorized"}, status=401)
    try:
        data = await request.json()
    except Exception:
        return _json({"ok": False, "error": "bad json"}, status=400)

    session = str(data.get("session", "")).strip()
    key = str(data.get("key", "")).strip()
    answer = str(data.get("answer", "")).strip()
    confirm = bool(data.get("confirm"))
    text = data.get("text")
    text = str(text).strip() if text is not None else None
    # A pick's NOTE (Claude preview menus: the option's own notes field), from the chat card. One line, typed as is.
    note = data.get("note")
    if note is not None and (not isinstance(note, str) or len(note) > ANSWER_TEXT_MAX or not note_is_one_line(note)):
        return _json({"ok": False, "error": "a note is one line of text (no line breaks or control characters)"},
                     status=400)
    if note is not None and text:
        return _json({"ok": False, "error": "a note goes with a pick, not with your own words"}, status=400)
    if data.get("expect") is not None and _expect_key(session, data.get("expect")) is None:
        return _json({"ok": False, "error": "expect must be {question, context?} strings"},
                     status=400)
    _expect = _expect_key(session, data.get("expect"))

    if not session:
        return _json({"ok": False, "error": "session required"}, status=400)
    refusal = _protected_refusal(request, session)
    if refusal is not None:
        return _json(refusal, status=403)
    if _headless_seat_for(session):
        # Its pane holds the supervisor, not a menu: a headless seat's questions are cards.
        return _json({"ok": False, "reason": "headless",
                      "error": "this seat runs headless: answer its question on the card"}, status=409)
    if text is not None and len(text) > ANSWER_TEXT_MAX:
        return _json({"ok": False, "error": f"text exceeds {ANSWER_TEXT_MAX} chars"},
                     status=400)

    # RESPOND action (Contract B, DEC-1786882851): answer a permission prompt with
    # a free-text instruction ("No, and tell Claude what to do differently").
    # Two-phase like digits/submit; gated by PERM_RESPOND_ARMED (dry-run until
    # the operator arms). Distinct fail-closed reasons -> distinct HTTP codes (council Q3).
    if answer == "respond":
        if not text:
            return _json({"ok": False, "error": "text required for respond"}, status=400)
        if session not in _tmux_session_names():
            return _json({"ok": False, "error": "no such session"}, status=404)
        if not confirm:
            return _json({"ok": False, "needs_confirm": True,
                          "confirm_text": f"Send this instruction to {session}?"},
                         status=428)
        armed = os.environ.get("PERM_RESPOND_ARMED") == "1"
        import asyncio
        _st_now = await asyncio.get_event_loop().run_in_executor(
            None, _agent_status().get_agent_status, session)
        _pm = _st_now.get("pending_menu") if isinstance(_st_now, dict) else None
        if not isinstance(_pm, dict):                # never skip the check on a missed read
            return _json({"ok": False, "reason": "menu_gone"}, status=409)
        if _pm.get("kind") != "permission":          # respond answers permission prompts only
            return _json({"ok": False, "reason": "not_permission_prompt"}, status=400)
        if _terminal_only(_pm):
            return _json({"ok": False, "reason": "answer_in_terminal", "error": _terminal_only_reason(_pm)},
                         status=409)
        seen_ok, seen_reason = _could_have_seen(request, session, _pm, expect_key=_expect)
        if not seen_ok:
            return _json({"ok": False, "reason": seen_reason,
                          "error": _COULD_NOT_HAVE_SEEN[seen_reason]}, status=409)
        # The checked prompt is the only one this answer may reach: permission_respond reads
        # the screen again under the lock and sends nothing if a different prompt is up now.
        _checked = _perm_digest(session, _pm.get("question") or "", _pm.get("context") or "")

        def _respond_locked():
            # The lock is taken on the worker thread: holding it across an await would let a
            # concurrent request block the event loop on it, and then nothing could release it.
            with _session_send_lock(session):        # no interleave w/ walk/suggest/key
                return permission_respond(session, text, armed=armed, expect_digest=_checked)

        ok, info = await asyncio.get_event_loop().run_in_executor(None, _respond_locked)
        if ok:
            return _json({"ok": True, "armed": armed, **info})
        if info.get("reason") == "instance_mismatch":
            info = {**info, "error": _COULD_NOT_HAVE_SEEN["instance_mismatch"]}
        code = {"no_text_option": 422, "not_permission_prompt": 400,
                "menu_gone": 409, "instance_mismatch": 409}.get(info.get("reason"), 502)
        return _json({"ok": False, **info}, status=code)

    # DISMISS: refuse to answer the agent's own menu by pressing Escape, which is what the Dev terminal does.
    # Two-phase and checked exactly like a digit: the menu the card showed (`expect`) must be the one on
    # screen, it is read again under both send locks, and Escape is sent only if that same menu is still up.
    # Escape at any other moment would interrupt a working turn.
    if answer == "dismiss":
        if session not in _tmux_session_names():
            return _json({"ok": False, "error": "no such session"}, status=404)
        if not confirm:
            return _json({"ok": False, "needs_confirm": True,
                          "confirm_text": f"Dismiss the question on {session}?"}, status=428)
        import asyncio
        st = await asyncio.get_event_loop().run_in_executor(
            None, _agent_status().get_agent_status, session)
        menu = st.get("pending_menu") if isinstance(st, dict) else None
        if not isinstance(menu, dict):
            return _json({"ok": False, "reason": "menu_gone", "error": "menu no longer on screen"},
                         status=409)
        seen_ok, seen_reason = await asyncio.get_event_loop().run_in_executor(  # may read the agent's log
            None, lambda: _could_have_seen(request, session, menu, expect_key=_expect))
        if not seen_ok:
            return _json({"ok": False, "reason": seen_reason,
                          "error": _COULD_NOT_HAVE_SEEN[seen_reason]}, status=409)
        _checked = (menu.get("kind"), _menu_key(session, menu))

        def _dismiss_locked():
            # The cross-process pane lock first (docs/DELIVERY.md: every writer into a pane takes it), so
            # the router or a resume cannot type into this pane between the re-read and the Escape.
            with _pane_guard(session) as _pane_held, _session_send_lock(session):
                if not _pane_held:
                    return "busy"
                _st2 = _agent_status().get_agent_status(session)
                _pm2 = _st2.get("pending_menu") if isinstance(_st2, dict) else None
                if not isinstance(_pm2, dict):
                    return "gone"
                if (_pm2.get("kind"), _menu_key(session, _pm2)) != _checked:
                    return "changed"
                return _tmux("send-keys", "-t", _st(session), "Escape")

        r = await asyncio.get_event_loop().run_in_executor(None, _dismiss_locked)
        if r == "busy":
            return _json({"ok": False, "reason": "busy",
                          "error": "another sender is typing into this pane; nothing was sent"}, status=409)
        if r == "gone":
            return _json({"ok": False, "reason": "menu_gone", "error": "menu no longer on screen"},
                         status=409)
        if r == "changed":
            return _json({"ok": False, "reason": "instance_mismatch",
                          "error": _COULD_NOT_HAVE_SEEN["instance_mismatch"]}, status=409)
        if r.returncode != 0:
            return _json({"ok": False, "error": "tmux send-keys failed"}, status=502)
        if menu.get("kind") == "permission":
            _mark_instance_answered(session, menu.get("question") or "", menu.get("context") or "")
        _record_menu_answer(request, session, menu, dismissed=True)
        try:                                          # its mirror card clears now, not at the next reconcile
            _ast = ApprovalStore(); _ast.migrate(); _ast.resolve_pending_menus_for_session(session)
        except Exception as _re:  # noqa: BLE001 — the dismiss itself landed
            print(f"[watch_gateway] dismiss: mirror resolve failed ({session}): {_re}", file=sys.stderr)
        return _json({"ok": True, "dismissed": True})

    if not key:
        return _json({"ok": False, "error": "session and key required"}, status=400)

    # SUBMIT action (DEC-1786849794): commit a multi-tab AskUserQuestion by
    # navigating to the Submit tab then Enter. Two-phase like digits. DRY-RUN
    # unless the operator has armed it (MENU_SUBMIT_ARMED env) — the LIVE submit is a
    # SEPARATE the operator arm-go; until then the verb navigates + verifies + logs
    # 'would submit' but never presses Enter. Fail-closed inside menu_submit.
    if key == "submit":
        if session not in _tmux_session_names():
            return _json({"ok": False, "error": "no such session"}, status=404)
        if not confirm:
            return _json({"ok": False, "needs_confirm": True,
                          "confirm_text": f"Submit answers to {session}?"}, status=428)
        import asyncio
        answers = data.get("answers")
        # MULTI-PART batch (DEC-1786866488 §C): answers[] -> menu_batch_submit,
        # gated by its OWN arm flag (MENU_MULTIPART_SUBMIT_ARMED) — a moved
        # multi-part surface must NOT inherit the single-part MENU_SUBMIT_ARMED.
        if isinstance(answers, list):
            armed = _menu_multipart_armed()
            # Clean FIRST, so the text arm counts exactly what the replay would type.
            answers, bad = _clean_batch_answers(answers)
            if bad is not None:
                return _json({"ok": False, "multipart": True, "error": bad}, status=400)
            if armed and any(a.get("text") for a in answers) and not _menu_submit_text_armed():
                return _json({"ok": False, "multipart": True, "armed": True,
                              "reason": "free_text_not_armed"}, status=409)
            # A BATCH MUST NAME THE MENU IT ANSWERS: without a card the gateway cannot tell menu A
            # from the menu that opened after it, so a retry after a false failure can press A's
            # digits into menu B. The legacy leg has no identity gate at all, and the durable leg
            # takes identity from the CURRENT anchor. Armed + no card_id -> 409; with one, it is
            # bound exactly as /menu-submit binds it (expect_row_id).
            card_id = data.get("card_id")
            if card_id is not None and not isinstance(card_id, str):
                return _json({"ok": False, "error": "card_id must be a string"}, status=400)
            if armed and not card_id:
                return _json({"ok": False, "multipart": True, "armed": True,
                              "reason": "use_menu_submit",
                              "detail": "a multi-part answer must name its card: send card_id, "
                                        "or use POST /menu-submit"}, status=409)
            # condition-6 (DEC-1787700374): DURABLE-FIRST multi-part submit —
            # persist the batch onto the durable approval_requests row BEFORE the
            # live-pane replay, so a `menu_gone` can never evaporate the operator's answers
            # (the Bug-3 answer-loss class). Requires a durable anchor (a store-but-
            # mark row); when absent (store-but-mark off) it returns no_durable_row
            # and we FALL BACK to the legacy pane-only path — byte-identical to
            # today, a strict no-regression during the store-but-mark rollout.
            _batch_surface, _batch_answered_by = _gateway_answer_tags({})
            _batch_device = _answer_device(request)
            if _web_actor(request, _batch_device):
                _batch_surface = "web"     # the dashboard's API names itself (X-Actor operator:web[:<user>])

            def _durable_submit():
                if armed:
                    agy = _agy_identity_refusal(session)
                    if agy is not None:
                        return "durable", False, agy
                st = ApprovalStore(); st.migrate()
                # The replay never toggles the own-words option (it is typed), so picking it with
                # no text would persist a batch whose part gets no key at all.
                _ft_bad = _free_text_option_without_text(st.pending_menu_row_for_session(session), answers)
                if _ft_bad is not None:
                    return "durable", False, {"reason": "batch_validation",
                                              "detail": f"part {_ft_bad}: the own-words option needs text"}
                dok, dinfo = durable_first_batch_submit(
                    session, answers, store=st, armed=armed, require_identity_gate=armed,
                    # A multi-part submit is no less an answer on the operator's behalf than
                    # a single-part one, and it is the path the headset uses for a paged
                    # AskUserQuestion — so "what did this device approve" must not have a
                    # hole exactly there. This caller passed NO provenance at all before.
                    surface=_batch_surface, answered_by=_batch_answered_by,
                    device=_batch_device, expect_row_id=card_id or None)
                if not dok and dinfo.get("reason") == "no_durable_row" and not (armed or card_id):
                    # LEGACY pane-only path (no durable anchor yet). Preserves the
                    # pre-condition-6 behavior exactly, including the F6-polish-1
                    # mirror-resolve on a verified armed submit.
                    lok, linfo = menu_batch_submit(session, answers=answers, armed=armed)
                    if lok and armed:
                        try:
                            n = st.resolve_pending_menus_for_session(session)
                            if n:
                                print(f"[watch_gateway] menu_batch_submit: resolved {n} "
                                      f"mirror row(s) for {session} on verified submit",
                                      file=sys.stderr)
                        except Exception as _re:
                            print(f"[watch_gateway] menu_batch_submit mirror-resolve "
                                  f"failed ({session}): {_re}", file=sys.stderr)
                    return "legacy", lok, linfo
                return "durable", dok, dinfo
            leg, ok, info = await asyncio.get_event_loop().run_in_executor(
                None, _durable_submit)
            if ok:
                # A menu_gone AFTER a durable persist is SUCCESS-WITH-NOTICE (200),
                # NOT a 409-loss — that is the Bug-3 fix. The client keys on
                # delivered/notice to show "answer landed, agent will process it".
                return _json({"ok": True, "armed": armed, "multipart": True, **info})
            if leg == "durable":
                # answer NOT persisted — an honest, client-fixable refusal.
                code = 422 if info.get("reason") == "batch_validation" else 409
            else:
                code = 409 if info.get("reason") == "menu_gone" else 502
            return _json({"ok": False, "multipart": True, **info}, status=code)
        # SINGLE-PART (DEC-1786849794): navigate to Submit tab then Enter, gated
        # by MENU_SUBMIT_ARMED.
        armed = os.environ.get("MENU_SUBMIT_ARMED") == "1"
        expect_q = text if text else None      # optional question-match guard
        ok, info = await asyncio.get_event_loop().run_in_executor(
            None, lambda: menu_submit(session, expect_question=expect_q,
                                      dry_run=not armed))
        if ok:
            return _json({"ok": True, "armed": armed, **info})
        code = 409 if info.get("reason") in (
            "menu_gone", "menu_changed", "no_submit_tab",
            "submit_tab_unreached") else 502
        return _json({"ok": False, **info}, status=code)

    # v1: digits only. Non-digit keys are gated behind the hazardous-key
    # policy table — a future agent-state-truth build.
    if key not in ALLOWED_AGENT_KEYS:
        return _json({"ok": False,
                      "error": "key not enabled \u2014 awaiting keybar policy build"},
                     status=403)

    if session not in _tmux_session_names():
        return _json({"ok": False, "error": "no such session"}, status=404)

    # Fetch detector status (same seam handle_agent_screen uses) to check
    # for a pending_menu — the menu IS the state proof that a digit is safe.
    import asyncio
    st = await asyncio.get_event_loop().run_in_executor(
        None, _agent_status().get_agent_status, session)
    if not (isinstance(st, dict) and st.get("pending_menu")):
        return _json({"ok": False,
                      "error": "no pending menu on screen",
                      "state": _STATE_MAP.get(st.get("state"), st.get("state"))
                      if isinstance(st, dict) else "unknown"},
                     status=409)
    if _terminal_only(st["pending_menu"]):
        return _json({"ok": False, "reason": "answer_in_terminal",
                      "error": _terminal_only_reason(st["pending_menu"])}, status=409)

    # A multi-select (checkbox) menu does not commit on a digit: the digit only ticks a box, and the
    # question stays open until Submit. Sending it here and answering 200 told the surface the question
    # was answered while it stayed on the pane. Nothing is typed; the answer goes through Submit
    # (key "submit" with answers[], or POST /menu-submit). 423, not 409: the surfaces read 409 as "the menu is
    # gone" and show their own words, and this menu is still there; a 423 shows the error sentence as written.
    # "Chat about this" is not a box: it sits below the options as an action, and its digit ends the question
    # as on a single-choice menu, so it still goes through. Checked BEFORE the confirm phase, so a voice
    # client is not asked "Send 3?" only to be refused.
    _pm = stamp_input_kinds(dict(st["pending_menu"]))
    _opt = next((o for o in (_pm.get("options") or [])
                 if isinstance(o, dict) and o.get("n") == key), None)
    if _pm.get("checkbox") and not (_opt and _opt.get("input_kind") == "chat"):
        return _json({"ok": False, "reason": "multi_select",
                      "error": "This question takes several choices, so one tap cannot answer it. Nothing was "
                               "sent; tick your choices and press Submit."}, status=423)

    # Two-phase: first call (confirm absent/false) -> preview; second call
    # (confirm=true) -> actually send the key.
    if not confirm:
        return _json({"ok": False, "needs_confirm": True,
                      "confirm_text": f"Send {key} to {session}?"},
                     status=428)

    # §1a free-text on the CHAT lane: `text` present -> the target option must
    # be a free_text-class option, and the answer rides the verified
    # three-phase (digit -> literal text -> Enter) — never a bare digit that
    # strands an open TUI field (the operator live-finding 07:27).
    menu = stamp_input_kinds(dict(st["pending_menu"]))
    seen_ok, seen_reason = await asyncio.get_event_loop().run_in_executor(      # may read the agent's log
        None, lambda: _could_have_seen(request, session, menu, expect_key=_expect))
    if not seen_ok:
        return _json({"ok": False, "reason": seen_reason,
                      "error": _COULD_NOT_HAVE_SEEN[seen_reason]}, status=409)
    opt = next((o for o in (menu.get("options") or [])
                if isinstance(o, dict) and o.get("n") == key), None)
    if text:
        if not opt or opt.get("input_kind") != "free_text":
            return _json({"ok": False,
                          "error": "text is only valid for a free_text option "
                                   "(\u201cType something\u201d)"}, status=400)
        ok, info = await asyncio.get_event_loop().run_in_executor(
            None, menu_resume_free_text, session, key, text, menu.get("question"))
        if ok:
            _record_menu_answer(request, session, menu, option_n=key, text=text)
            return _json({"ok": True, "sent": key, "text_len": len(text),
                          **{k: v for k, v in info.items() if k == "attempts"}})
        if info.get("reason") == "menu_gone":
            return _json({"ok": False, "error": "menu no longer on screen"}, status=409)
        if info.get("reason") == "busy":
            return _json({"ok": False, "reason": "busy",
                          "error": "another sender is typing into this pane; nothing was sent"}, status=409)
        phase = f" (phase {info['phase']})" if info.get("phase") else ""
        return _json({"ok": False,
                      "error": f"free-text submit failed: {info.get('reason', 'unknown')}{phase}"},
                     status=502)
    if note is not None:
        # The same replay a card's note uses (approval_resume -> menu_resume_note): arrows onto the option, `n`, the
        # note typed literally, Enter, each step verified; it takes both send locks itself. A screen it cannot read
        # as this option's notes field refuses BEFORE anything is typed: the person is told plainly and taps again.
        if not opt or opt.get("input_kind") in ("free_text", "chat"):
            return _json({"ok": False, "error": "a note goes with one of the options"}, status=400)
        # Only where a card takes one (menu_structured stamps notes:true): a preview option on a single-question menu.
        # On a multi-part menu Enter would move to the next part, and the replay could read that as done.
        sm = await asyncio.get_event_loop().run_in_executor(None, _structured_menu, session, menu)
        sopt = next((o for o in ((sm or {}).get("options") or []) if isinstance(o, dict) and o.get("n") == key), None)
        if (menu.get("part_count") or 1) > 1 or not sopt or sopt.get("notes") is not True:
            from approval_resume import NOTE_NOT_SENT
            return _json({"ok": False, "reason": "notes_unsupported", "not_sent": NOTE_NOT_SENT,
                          "error": "This option takes no note here. Nothing was typed."}, status=409)
        ok, info = await asyncio.get_event_loop().run_in_executor(
            None, menu_resume_note, session, key, note, menu.get("question"))
        if ok:
            _record_menu_answer(request, session, menu, option_n=key, note=note,
                                note_seen=bool(info.get("note_seen")))
            try:                                      # its mirror card clears now, not at the next reconcile
                _ast = ApprovalStore(); _ast.migrate(); _ast.resolve_pending_menus_for_session(session)
            except Exception as _re:  # noqa: BLE001 — the pick + note landed
                print(f"[watch_gateway] note pick: mirror resolve failed ({session}): {_re}", file=sys.stderr)
            # note_seen: the note was read on screen before Enter (False = the pick landed; the note is unconfirmed)
            return _json({"ok": True, "sent": key, "note_len": len(note), "note_seen": bool(info.get("note_seen"))})
        reason = info.get("reason") or "unknown"
        if reason in ("unverified_focus", "no_notes_field", "notes_unsupported"):     # nothing was typed
            from approval_resume import NOTE_NOT_SENT
            return _json({"ok": False, "reason": reason, "not_sent": NOTE_NOT_SENT, "error": NOTE_NOT_SENT},
                         status=409)
        if reason == "menu_gone":
            return _json({"ok": False, "reason": reason, "error": "menu no longer on screen"}, status=409)
        if reason == "busy":
            return _json({"ok": False, "reason": "busy",
                          "error": "another sender is typing into this pane; nothing was sent"}, status=409)
        phase = f" (phase {info['phase']})" if info.get("phase") else ""
        return _json({"ok": False, "reason": reason,
                      "error": f"the pick and note could not be confirmed: {reason}{phase}. "
                               "Look at the agent's screen before trying again."}, status=502)
    if opt and opt.get("input_kind") == "free_text":
        # The write-in digit ALONE opens an empty text field and leaves it open in the pane. Words that strip to
        # nothing (only U+001C-U+001F or U+0085, which a client may not count as blank) used to fall through to here
        # and press it with 200 (avatar-escape-dev msg_e66160d9). Refused; nothing is pressed.
        return _json({"ok": False, "reason": "words_required",
                      "error": "This option takes your own words. Nothing was sent."}, status=400)

    # Send the digit; with Enter for Gemini / Antigravity (menus commit on digit + Enter). For Claude Code a
    # permission prompt commits on its digit, but an AskUserQuestion since 2.1.260 reads "Enter to select": the
    # digit only moves the highlight (pm-intentmagic, gm msg_28647aec: two picks highlighted option 1 and the
    # agent sat waiting; that capture parsed as yes_no, not enter_select, so the chrome cannot be trusted to say
    # which). So after the digit the screen is read again: the SAME question still up -> Enter, then verified gone
    # (_submit_if_still_up). A permission prompt keeps the digit alone (it commits on it), and a menu the digit
    # ended, or replaced (the next question of a multi-question ask), gets no Enter. A "Chat about this" digit stays
    # digit-only: it ends the question by itself. (A "Type something" digit never gets here: without words it is
    # refused above, with words it rides menu_resume_free_text.)
    # Held under the per-session send mutex (F3), on a worker thread. The screen is read again
    # under the lock and nothing is sent unless the menu checked above (same kind, same question
    # and context) is still the one up.
    _checked = (menu.get("kind"), _menu_key(session, menu))
    _plain_pick = (menu.get("kind") != "permission"
                   and not (opt and opt.get("input_kind") in ("free_text", "chat")))

    def _send_locked():
        # Both locks, pane lock first, as verified_inject takes them: the in-process one alone does not stop
        # the router (another process) typing into this pane between the re-read and the digit.
        with _pane_guard(session) as _pane_held, _session_send_lock(session):
            if not _pane_held:
                return "busy"
            _st2 = _agent_status().get_agent_status(session)
            _pm2 = _st2.get("pending_menu") if isinstance(_st2, dict) else None
            if not isinstance(_pm2, dict):
                return "gone"
            if (_pm2.get("kind"), _menu_key(session, _pm2)) != _checked:
                return "changed"
            if _is_gemini_session(session):
                return _tmux("send-keys", "-t", _st(session), key, "Enter")
            _r = _tmux("send-keys", "-t", _st(session), key)
            if _r.returncode != 0 or not _plain_pick:
                return _r
            return _submit_if_still_up(session, _pm2, _r)

    r = await asyncio.get_event_loop().run_in_executor(None, _send_locked)
    if r == "unverified":
        return _json({"ok": False, "reason": "unverified_submit",
                      "error": "Your choice was typed but the question is still open on the agent's screen. "
                               "Nothing was recorded; try again, or answer it in the terminal."}, status=502)
    if r == "busy":
        return _json({"ok": False, "reason": "busy",
                      "error": "another sender is typing into this pane; nothing was sent"}, status=409)
    if r == "gone":
        return _json({"ok": False, "reason": "menu_gone", "error": "menu no longer on screen"},
                     status=409)
    if r == "changed":
        return _json({"ok": False, "reason": "instance_mismatch",
                      "error": _COULD_NOT_HAVE_SEEN["instance_mismatch"]}, status=409)
    if r.returncode != 0:
        return _json({"ok": False, "error": "tmux send-keys failed"}, status=502)
    # Per-instance identity (DEC-1786771513): an answer is a CONFIRMED clear.
    # Mark this permission prompt answered in-process so the next same-question
    # prompt bumps instance_n PROMPTLY (closes the <1s poll-gap hole that a
    # scan-only reset would miss). Permission-only; best-effort, never fatal.
    if menu.get("kind") == "permission":
        _mark_instance_answered(session, menu.get("question") or "", menu.get("context") or "")
    _record_menu_answer(request, session, menu, option_n=key)
    try:                                              # its mirror card clears now, not at the next reconcile (~7 min seen)
        _ast = ApprovalStore(); _ast.migrate(); _ast.resolve_pending_menus_for_session(session)
    except Exception as _re:  # noqa: BLE001 — the answer itself landed
        print(f"[watch_gateway] agent-key: mirror resolve failed ({session}): {_re}", file=sys.stderr)
    return _json({"ok": True, "sent": key})


# How long a digit gets to end a menu by itself before the screen is read again (/agent-key). A permission prompt
# is gone well inside it; a 2.1.260 AskUserQuestion is still up with the option highlighted.
AGENT_KEY_DIGIT_SETTLE_S = 0.3


def _same_ask(a, b):
    """The same question still on screen: same kind, same question text (whitespace ignored). Not the context: an
    AskUserQuestion with previews redraws its preview pane when the highlight moves, and that is the same ask."""
    if not isinstance(a, dict) or not isinstance(b, dict):
        return False
    return a.get("kind") == b.get("kind") and _q_norm(a.get("question")) == _q_norm(b.get("question"))


def _submit_if_still_up(session, menu, sent):
    """After a digit on a Claude Code menu (under the caller's pane + session locks): when the same question is
    still up once the digit had time to land, it only highlighted ("Enter to select") -> Enter, then verify the
    question went away. Returns `sent` (the digit's result) when the digit ended it, the Enter's result once the
    question is gone, "unverified" when it is still up after Enter, or a failed send's result."""
    import time as _time
    _time.sleep(AGENT_KEY_DIGIT_SETTLE_S)
    st = _agent_status().get_agent_status(session)
    if not _same_ask((st or {}).get("pending_menu") if isinstance(st, dict) else None, menu):
        return sent
    r = _tmux("send-keys", "-t", _st(session), "Enter")
    if r.returncode != 0:
        return r
    for wait_s in MENU_COMMIT_VERIFY_WAITS_S:
        _time.sleep(wait_s)
        st = _agent_status().get_agent_status(session)
        if not _same_ask((st or {}).get("pending_menu") if isinstance(st, dict) else None, menu):
            return r
    return "unverified"


# ---------------------------------------------------------------------------
# POST /menu-answer — answer a LIVE in-agent menu by digit, no card round-trip.
#
# The card path (/approval-answers) waits for menu_bridge to mint a row, which lags the
# on-screen menu by seconds; a device that already SEES the menu (GET /agent-screen) had to
# wait for it. This answers the pane directly, under `approve`, with the card path's own
# sender (menu_resume_keypress: digit + Enter for Claude Code, verified resolved).
#
# The device's `expect` block is the thing CHECKED, never the source of truth: the gateway
# re-reads the pane and refuses unless what is there is exactly what the device showed.
# Every refusal presses ZERO keys. Deliberately narrower than a card answer:
#   - single digit 1-9 only (shape gate before anything; never a key NAME — #173)
#   - kind=='permission' refused: its only transport is /agent-key (menu_bridge_core)
#   - ambiguous_options refused (#174: the digit seen is not the digit that fires)
#   - multi-part / unhydrated refused: /menu-submit's job, not this route's
#   - free_text and chat options refused: no text rides this route (v1); answer those on the card
# ---------------------------------------------------------------------------
_MENU_ANSWER_N_RE = re.compile(r"\A[1-9]\Z")


def _norm_opts(opts):
    out = []
    for o in (opts or []):
        if not isinstance(o, dict):
            return None
        out.append((str(o.get("n", "")), _q_norm(str(o.get("label", "")))))
    return out


def menu_answer_live(session, option_n, expect, *, read_fn=None, press_fn=None):
    """(ok, info). Pure over read_fn/press_fn for hermetic tests.

    read_fn() -> the live pending_menu (or None); press_fn(n, question) -> (ok, info) and is
    called AT MOST once, only after every check below has passed."""
    read_fn = read_fn or (lambda: _current_menu(session))
    press_fn = press_fn or (lambda n, q: menu_resume_keypress(session, n, expect_question=q))

    if isinstance(option_n, bool) or not isinstance(option_n, str) \
            or not _MENU_ANSWER_N_RE.match(option_n):
        return False, {"reason": "bad_option_n"}
    if not isinstance(expect, dict):
        return False, {"reason": "bad_expect"}
    want_q = _q_norm(expect.get("question") if isinstance(expect.get("question"), str) else "")
    want_opts = _norm_opts(expect.get("options"))
    if not want_q or not want_opts:
        return False, {"reason": "bad_expect"}

    menu = read_fn()
    if not isinstance(menu, dict) or not menu.get("options"):
        return False, {"reason": "menu_gone"}
    menu = stamp_input_kinds(dict(menu))
    if menu.get("kind") == "permission":
        return False, {"reason": "permission_menu"}
    if menu.get("menu_family") == "codex":
        # A codex menu is answered only from its card (apply_answer checks the person and the live screen first).
        return False, {"reason": "answer_in_terminal"}
    if menu.get("ambiguous_options"):
        return False, {"reason": "ambiguous_options"}
    parts = menu.get("parts") or []
    if menu.get("needs_hydration") or (menu.get("part_count") or 1) > 1 or len(parts) > 1:
        return False, {"reason": "multi_part"}

    have_q = _q_norm(menu.get("question"))
    if not have_q or not (have_q in want_q or want_q in have_q):
        return False, {"reason": "menu_changed", "why": "question"}
    if _norm_opts(menu.get("options")) != want_opts:
        return False, {"reason": "menu_changed", "why": "options"}

    opt = next((o for o in menu["options"] if o.get("n") == option_n), None)
    if opt is None:
        return False, {"reason": "option_not_on_menu"}
    kind = opt.get("input_kind") or "direct"
    if kind != "direct":
        return False, {"reason": f"{kind}_option"}   # free_text_option | chat_option

    ok, info = press_fn(option_n, menu.get("question"))
    return ok, {**(info or {}), "sent": option_n} if ok else dict(info or {})


MENU_ANSWER_AUDIT_PATH = os.environ.get(
    "WATCH_GATEWAY_MENU_ANSWER_AUDIT",
    str(Path(__file__).resolve().parent.parent / "logs" / "menu-answer-audit.jsonl"))


def _menu_submit_audit_line(session, card_id, answers, armed, device, ok, info):
    """One /menu-submit audit row. `ok` alone hid a 200 that delivered nothing (the 12-01 lab: ok true,
    reason null, the answer never on the pane): the row also says whether the pane replay delivered it,
    and if not, the reason and the step it stopped at (gm msg_d0e51e99 (3))."""
    import time as _time
    info = info if isinstance(info, dict) else {}
    replay = info.get("replay") if isinstance(info.get("replay"), dict) else {}
    return {"ts": _time.time(), "route": "menu-submit", "session": session, "card_id": card_id,
            "parts": [a.get("part") for a in answers if isinstance(a, dict)], "armed": armed,
            "device": device, "ok": ok, "reason": info.get("reason"),
            "delivered": info.get("delivered"), "delivery": info.get("delivery"),
            "replay_reason": replay.get("reason"), "replay_phase": replay.get("phase")}


async def handle_menu_answer(request):
    """POST /menu-answer {session, option_n, expect:{question, options:[{n,label}]}}."""
    if not _authorized(request):
        return _json({"ok": False, "error": "unauthorized"}, status=401)
    try:
        data = await request.json()
    except Exception:
        return _json({"ok": False, "error": "bad json"}, status=400)
    if not isinstance(data, dict):
        return _json({"ok": False, "error": "bad json"}, status=400)
    session = data.get("session")
    if not isinstance(session, str) or session not in _tmux_session_names():
        return _json({"ok": False, "error": "no such session"}, status=404)

    import asyncio
    import time as _time

    def _run():
        with _session_send_lock(session):     # no interleave with walk/suggest/key/answer
            return menu_answer_live(session, data.get("option_n"), data.get("expect"))

    ok, info = await asyncio.get_event_loop().run_in_executor(None, _run)
    device = _answer_device(request)
    try:
        p = Path(MENU_ANSWER_AUDIT_PATH)
        p.parent.mkdir(parents=True, exist_ok=True)
        with open(p, "a") as f:
            f.write(json.dumps({"ts": _time.time(), "session": session,
                                "option_n": data.get("option_n"), "device": device,
                                "ok": ok, "reason": info.get("reason")}) + "\n")
    except OSError:
        pass
    if ok:
        # The pane is answered; clear the bridge's card(s) for it so no surface offers a
        # second answer to a menu that is gone (same call the verified batch submit makes).
        try:
            st = ApprovalStore(); st.migrate()
            info["cards_resolved"] = st.resolve_pending_menus_for_session(session)
        except Exception as e:  # noqa: BLE001 — the answer landed; card cleanup is best-effort
            print(f"[watch_gateway] /menu-answer card resolve failed ({session}): {e}",
                  file=sys.stderr)
        return _json({"ok": True, **info})
    code = {"bad_option_n": 400, "bad_expect": 400, "menu_gone": 409, "menu_changed": 409,
            "unverified_submit": 502, "send_failed": 502, "no_session": 404}.get(
                info.get("reason"), 422)
    return _json({"ok": False, **info}, status=code)


def _free_text_option_without_text(row, answers):
    """The part index whose ns picks its own-words option with no text, else None. The replay
    DROPS that option (it is typed, never toggled), so the part would get no key at all while
    the batch is already persisted. Needs the hydrated anchor; without one, nothing to check."""
    menu = _menu(row) if isinstance(row, dict) else None
    parts = (menu or {}).get("parts")
    if not isinstance(parts, list):
        return None
    by_index = {p.get("index"): p for p in parts if isinstance(p, dict)}
    for a in answers:
        part = by_index.get(a.get("part"))
        if part is None or a.get("text"):
            continue
        ft = _part_free_text_n({"parts": [part]})
        if ft is not None and str(ft) in [str(n) for n in a.get("ns") or []]:
            return a.get("part")
    return None


def _clean_batch_answers(answers):
    """(clean, None) or (None, error). The ONE shape every multi-part submit replays: answers[] of
    {part: distinct int, ns: [digit strings], text?: non-blank str <= ANSWER_TEXT_MAX}, or
    {part, skipped: true} for a part the person chose to leave unanswered (no ns, no text: a skip
    that carries an answer is a contradiction, refused rather than guessed at). The arm
    gates read `text` from THIS result, so a value they would not count (whitespace, a non-string)
    can never reach the replay that types it; ints in ns become strings because the validator
    compares str(n) while the replay presses the RAW value."""
    if not isinstance(answers, list) or not answers or not all(isinstance(a, dict) for a in answers):
        return None, "answers[] of objects required"
    seen_parts = set()
    clean = []
    for a in answers:
        t = a.get("text")
        if t is not None and (not isinstance(t, str) or len(t) > ANSWER_TEXT_MAX):
            return None, f"text must be a string of <= {ANSWER_TEXT_MAX} chars"
        pi = a.get("part")
        if not isinstance(pi, int) or isinstance(pi, bool) or pi in seen_parts:
            return None, "each answer needs a distinct integer part"
        seen_parts.add(pi)
        if a.get("skipped") is True:
            if a.get("ns") or (isinstance(t, str) and t.strip()):
                return None, f"part {pi}: a skipped part cannot carry an answer"
            clean.append({"part": pi, "skipped": True})
            continue
        ns = a.get("ns") or []
        if not isinstance(ns, list):
            return None, f"part {pi}: ns must be a list"
        norm = []
        for n in ns:
            if isinstance(n, int) and not isinstance(n, bool):
                n = str(n)
            if not isinstance(n, str) or not n.isdigit():
                return None, f"part {pi}: ns entries must be option numbers"
            norm.append(n)
        c = {"part": pi, "ns": norm}
        if t and t.strip():            # whitespace-only is no answer: never typed into a pane
            c["text"] = t
        clean.append(c)
    return clean, None


def _agy_identity_refusal(session):
    """menu_submit_agy takes no expect_questions, so on an agy pane the identity gate would be
    OFF. Either signal refuses: the RUNTIME (no pane read, so a missed menu read cannot pass it)
    or the menu family the replay itself will probe."""
    cur = _current_menu(session)
    if _is_gemini_session(session) or (isinstance(cur, dict) and cur.get("menu_family") == "agy"):
        return {"reason": "identity_gate_unavailable", "family": "agy"}
    return None


def _menu_submit_text_armed() -> bool:
    """Own words in a multi-part answer are typed into the pane unless the operator opts out
    (MENU_MULTIPART_TEXT_ARMED=0), the same posture as the option arm: the submit is bound to its card
    and replays only through the identity gate."""
    return os.environ.get("MENU_MULTIPART_TEXT_ARMED", "1") != "0"


def _menu_multipart_armed() -> bool:
    """Multi-part submits press keys unless the operator opts out (MENU_MULTIPART_SUBMIT_ARMED=0).

    ON by default because the armed paths are now the SAFE ones: every armed batch must name its
    card (/menu-submit card_required, /agent-key use_menu_submit), is bound to it on the
    orchestrator's own lookup, replays only with the identity gate, and never takes the
    identity-less pane-only leg. Unarmed, an app's answer is a dry run that reaches no agent,
    which on a default install is the failure that matters. Own-words text is its own arm
    (MENU_MULTIPART_TEXT_ARMED), also on unless opted out."""
    return os.environ.get("MENU_MULTIPART_SUBMIT_ARMED", "1") != "0"


async def handle_menu_submit(request):
    """POST /menu-submit {session, answers:[{part, ns:[..], text?}], confirm, card_id?}

    Approve-scoped multi-part submit. Same orchestrator, arm and identity gate as /agent-key's
    batch leg (durable_first_batch_submit, MENU_MULTIPART_SUBMIT_ARMED, expect_questions from
    the durable anchor). Deliberate differences, because a DEVICE is calling, not an operator:
      - NO legacy pane-only fallback: no durable anchor -> 409 no_durable_row. That leg has no
        identity gate, so it could replay the operator's old answer into a different, newer menu.
      - card_id (optional) must equal the anchor row's id -> else 409 card_mismatch: the tap is
        bound to the card the device drew.
      - armed + any own-words text -> 409 free_text_not_armed unless MENU_MULTIPART_TEXT_ARMED=1
        (option-only arm first while free-text replay is still WIP). Unarmed it is a dry-run, so
        text is allowed there: the plan shows what would be typed.
    Unarmed = the pure dry-run durable_first_batch_submit already returns (would_submit + plan,
    nothing persisted, nothing pressed)."""
    if not _authorized(request):
        return _json({"ok": False, "error": "unauthorized"}, status=401)
    try:
        data = await request.json()
    except Exception:
        return _json({"ok": False, "error": "bad json"}, status=400)
    if not isinstance(data, dict):
        return _json({"ok": False, "error": "bad json"}, status=400)
    session = data.get("session")
    if not isinstance(session, str) or session not in _tmux_session_names():
        return _json({"ok": False, "error": "no such session"}, status=404)
    refusal = _protected_refusal(request, session)
    if refusal is not None:
        return _json(refusal, status=403)
    answers, bad = _clean_batch_answers(data.get("answers"))
    if bad is not None:
        return _json({"ok": False, "error": bad}, status=400)
    card_id = data.get("card_id")
    if card_id is not None and not isinstance(card_id, str):
        return _json({"ok": False, "error": "card_id must be a string"}, status=400)
    if data.get("confirm") is not True:
        return _json({"ok": False, "needs_confirm": True,
                      "confirm_text": f"Submit answers to {session}?"}, status=428)

    armed = _menu_multipart_armed()
    if armed and any(a.get("text") for a in answers) and not _menu_submit_text_armed():
        return _json({"ok": False, "multipart": True, "armed": True,
                      "reason": "free_text_not_armed"}, status=409)
    # Armed, the answer must name its card: with no card_id the identity comes
    # from whatever anchor is CURRENT, so a retry after the next menu was bridged would answer it.
    if armed and not card_id:
        return _json({"ok": False, "multipart": True, "armed": True,
                      "reason": "card_required"}, status=409)

    import asyncio
    import time as _time
    surface, answered_by = _gateway_answer_tags(data)
    device = _answer_device(request)
    if _web_actor(request, device):
        surface = "web"            # the dashboard's API (X-Actor operator:web): a chat or card answer, not a watch

    def _run():
        st = ApprovalStore(); st.migrate()
        row = st.pending_menu_row_for_session(session)
        if card_id is not None and not armed and (row or {}).get("id") != card_id:
            # Unarmed the orchestrator never looks the anchor up; check here so the dry-run
            # tells the device the truth. Armed, the orchestrator checks on its OWN lookup.
            return False, {"reason": "card_mismatch", "card_id": card_id,
                           "anchor_id": (row or {}).get("id")}
        bad = _free_text_option_without_text(row, answers)
        if bad is not None:
            return False, {"reason": "batch_validation",
                           "detail": f"part {bad}: the own-words option needs text"}
        if armed:
            agy = _agy_identity_refusal(session)
            if agy is not None:
                return False, agy
        return durable_first_batch_submit(session, answers, store=st, armed=armed,
                                          surface=surface, answered_by=answered_by,
                                          device=device, expect_row_id=card_id,
                                          require_identity_gate=True)

    ok, info = await asyncio.get_event_loop().run_in_executor(None, _run)
    try:
        p = Path(MENU_ANSWER_AUDIT_PATH)
        p.parent.mkdir(parents=True, exist_ok=True)
        with open(p, "a") as f:
            f.write(json.dumps(_menu_submit_audit_line(session, card_id, answers, armed, device, ok,
                                                       info)) + "\n")
    except OSError:
        pass
    if ok:
        return _json({"ok": True, "armed": armed, "multipart": True, **info})
    code = {"batch_validation": 422}.get(info.get("reason"), 409)
    return _json({"ok": False, "armed": armed, "multipart": True, **info}, status=code)


async def handle_agent_suggest(request):
    """POST /agent-suggest {session, suggestion_text} — accept the CLI ghost
    suggestion currently in `session`'s composer and submit it (spec §3b).

    Fail-closed: re-verifies idle + unchanged ghost + no typed text, then a
    two-phase Tab->verify->Enter with no-Enter-on-mismatch. Bearer-gated;
    gateway-owned send (the app NEVER raw send-keys). suggestion_text is the
    FULL untruncated value from /agent-screen (F6) — compare-only."""
    if not _authorized(request):
        return _json({"ok": False, "error": "unauthorized"}, status=401)
    try:
        data = await request.json()
    except Exception:
        return _json({"ok": False, "error": "bad json"}, status=400)
    session = str(data.get("session", "")).strip()
    suggestion_text = data.get("suggestion_text")
    suggestion_text = str(suggestion_text) if suggestion_text is not None else ""
    if not session or not suggestion_text.strip():
        return _json({"ok": False, "error": "session and suggestion_text required"},
                     status=400)
    if len(suggestion_text) > ANSWER_TEXT_MAX:
        return _json({"ok": False,
                      "error": f"suggestion_text exceeds {ANSWER_TEXT_MAX} chars"},
                     status=400)
    if session not in _tmux_session_names():
        return _json({"ok": False, "error": "no such session"}, status=404)
    import asyncio
    status, body = await asyncio.get_event_loop().run_in_executor(
        None, suggest_accept, session, suggestion_text)
    return _json(body, status=status)


# --- Onboarding handshake (the operator, 2026-09-18: strangers must be able to onboard on Saturday) --
# Contract from devex-review's ruling msg_b1135ce2, relayed by ios-watch-dev, which is
# building the iOS client against exactly this. /health is deliberately untouched: it has
# callers (doctor, supervisor, INSTALL.md), and it cannot answer the question these do.
#
# The problem: today ANY 200 counts as a gateway. Type the dashboard port instead of the
# gateway port and you get a FALSE GREEN — a broken app with no explanation. Identity turns
# that into the single most useful sentence on the screen, because only a real gateway says
# this exact thing.

GATEWAY_PROTOCOL = 1          # INTEGER, never semver. The client compares it numerically.
GATEWAY_SERVICE = "orchestraos-gateway"
GATEWAY_SURFACES = ["approvals", "chat", "voice"]


async def handle_gateway_identity(request):
    """GET /gateway/identity — UNAUTHENTICATED and FROZEN FOREVER.

    Never rename or remove a field; only add. It answers identically with, without, and
    with a WRONG bearer, because a phone probes this before it has a token — turning that
    into a 401 would hide the one sentence that tells the operator what they reached."""
    return _json({"service": GATEWAY_SERVICE, "protocol": GATEWAY_PROTOCOL})


def _capability_providers():
    """Providers this install can actually use, as free-string ids — the client renders
    FROM THE LIST and never from an enum, which is what keeps the phone provider-agnostic:
    it holds no provider key and no provider name of its own."""
    from pathlib import Path as _P
    root = _P(os.environ.get("ORCHESTRA_ROOT", str(_P(__file__).resolve().parents[1])))
    cfg = json.loads((root / "config" / "providers.json").read_text())
    out = []
    for prov in cfg.get("providers", []):
        pid = prov.get("id")
        if not pid:
            continue
        out.append({"id": str(pid), "kind": str(prov.get("kind") or "text")})
    return out


def _pending_count():
    """How many approvals are waiting — the same source /pending-approvals serves, so the
    badge the phone shows and the list it opens cannot disagree."""
    store = ApprovalStore(); store.migrate()
    return len(store.pending_to_notify() or [])


def _is_fleet_bearer(request):
    _, principal = _resolved_principal(request)
    if principal is None:
        principal = resolve_principal(request)
    return (principal or {}).get("id") == "legacy"


async def handle_menu_instance(request):
    """GET /menu-instance?session= -> {ok, session, instance: str|null, signature, question, kind,
    tool, decided_at, sticky}. The ONE resolver for the bridge (DEC-1791405753559307 phase 0): the
    bridge binds a row to `instance` only when `signature` (menu_instance.signature, one
    implementation) equals the signature of the menu IT captured on that tick, and on a timeout,
    non-200 or mismatch binds none (never a cached value). No menu -> instance/signature null. A
    resolver failure is 503, not a null that reads like "no instance". FLEET bearer only."""
    if not _authorized(request):
        return _json({"ok": False, "error": "unauthorized"}, status=401)
    if not _is_fleet_bearer(request):
        return _json({"ok": False, "reason": "fleet_only"}, status=403)
    session = request.query.get("session", "").strip()
    if not session or session not in _tmux_session_names():
        return _json({"ok": False, "error": "no such session"}, status=404)
    import asyncio, menu_instance
    loop = asyncio.get_event_loop()
    st = await loop.run_in_executor(None, _agent_status().get_agent_status, session)
    menu = st.get("pending_menu") if isinstance(st, dict) else None
    d = await loop.run_in_executor(None, menu_instance.decision_for, session, menu)
    if not menu:
        return _json({"ok": True, "session": session, "instance": None, "signature": None})
    if d is None:
        return _json({"ok": False, "session": session, "reason": "resolver_failed"}, status=503)
    return _json({"ok": True, "session": session, "kind": menu.get("kind"), **d})


async def handle_gateway_capabilities(request):
    """GET /gateway/capabilities — BEHIND THE BEARER, additive-only.

    Unknown keys are ignored by clients. An ABSENT block means UNKNOWN, never none: if the
    provider probe throws we omit `providers` rather than sending [], because [] is a claim
    ("this install has no providers") and we did not learn that. The endpoint still answers
    200 so the phone can tell 'unknown' from 'gateway broken'."""
    if not _authorized(request):
        return _json({"ok": False, "error": "unauthorized"}, status=401)
    body = {"surfaces": list(GATEWAY_SURFACES)}
    # The CALLER's own scopes, so a client renders what it may do from server truth instead
    # of hardcoding it or inferring it from the absence of an error. A device that holds only
    # read+approve+message learns that here rather than by being refused later.
    _, principal = _resolved_principal(request)
    principal = principal or {}
    if principal:
        # EXPANDED, never the raw `*`. The legacy fleet bearer holds scope ['*'] internally,
        # and a client that reads `scopes` as a list of verbs would conclude it may do NOTHING.
        # quest-orchestra hit exactly that reading, so the wire format is always the concrete
        # effective verbs and no client has to special-case a wildcard. `all_scopes` stays as
        # the honest signal that this credential is the unscoped one.
        raw = list(principal.get("scopes") or [])
        # the fleet bearer's EFFECTIVE verbs: every verb but the device-only ones (code, the register peer's), which
        # scopes_allow never grants to '*'
        from scripts.device_tokens import DEVICE_ONLY_VERBS as _DEV_ONLY
        body["scopes"] = [v for v in _ALL_VERBS if v not in _DEV_ONLY] if "*" in raw else raw
        body["all_scopes"] = "*" in raw
        body["device"] = {"id": principal.get("id"), "label": principal.get("label")}
    body["verbs"] = list(_ALL_VERBS)
    # Additive feature flags: a client shows a control only when its route exists here.
    # upload_fetch: GET/HEAD /upload/<name> exists. An app must work against a gateway that predates the
    # route, so it fetches only when this is advertised, else renders a chip.
    # voice_reopen: POST /approvals/{id}/reopen exists (reopen a card the register peer answered by voice).
    body["features"] = ["menu_submit", "push", "upload_fetch", "voice_reopen", "claude_auth"]
    # connect: /connect/* exists, and connect cards are served (menu.connect) to a client that sends
    # X-Client-Capabilities: connect (contract/notes/connect.md).
    body["features"].append("connect")
    # secret_submit: POST /secret-submit exists, and /pending-approvals serves secure forms to a client that sends
    # X-Client-Capabilities: secret_form.
    body["features"].append("secret_submit")
    # agent_thread: GET /agent-thread + /agent-thread/pairs exist, and /agents rows carry the org fields (parent,
    # project, display_name, full_name, role, role_title, external, leadership, pending_cards).
    body["features"].append("agent_thread")
    # agent_file: GET /agent-file exists AND the operator has allowlisted at least one [code] root.
    if _code_roots():
        body["features"].append("agent_file")
    # push_permission: a live permission prompt gets its own APNs push (approval_notify -> POST /push/send
    # {perm_session}). The watch drops its local permission banner only when this is advertised.
    if _push_ready():
        body["features"].append("push_permission")
    body["push"] = {"delivery": _push_delivery(), "bundle_ids": list(_push_bundle_ids())}
    body["menu_submit"] = {"armed": _menu_multipart_armed(),
                           "text_armed": _menu_submit_text_armed()}
    try:
        body["providers"] = _capability_providers()
    except Exception as e:  # noqa: BLE001 — absent means unknown; never a fabricated []
        log.warning(f"gateway/capabilities: provider probe failed, omitting the block: {e}")
    try:
        body["pending"] = _pending_count()
    except Exception as e:  # noqa: BLE001
        log.warning(f"gateway/capabilities: pending count failed, omitting: {e}")
    return _json(body)


def _pairing_store():
    """Where `orchestra pair` writes codes and this process redeems them. One file per code
    under the data dir, so the CLI and the gateway share them with no database and no
    running process between them."""
    from scripts.pairing import PairingStore
    return PairingStore(_pairing_dir())


def _data_dir():
    from pathlib import Path as _P
    return _P(os.environ.get("ORCHESTRA_DIR") or str(_P.home() / ".orchestra"))


def _pairing_dir():
    return _data_dir() / "state" / "pairing"


#: The id recorded as `minted_by` for anything the fleet bearer issues. A stable string rather
#: than the token or its hash, so rotation can revoke by it without the old secret being stored.
FLEET_MINTER_ID = "legacy-fleet-token"


async def handle_device_upgrade(request):
    """POST /device/upgrade {label, scopes[]} -> {device_id, token, scopes} — AUTHENTICATED.

    Shaw does not want to retype a pairing code on a headset he is already wearing. So a caller
    that ALREADY holds a credential can exchange it for a narrower, per-device one without a
    second trip through the typed code.

    This is the only route that MINTS a credential, so it is the one place where getting the
    conditions wrong hands out power rather than merely leaking it. All five, and why:

    (a) ONLY `read`, `approve`, `message` are mintable here (device_tokens.HTTP_MINTABLE), as an
        ALLOWLIST so a verb added later is not mintable until someone decides it is. `inject`,
        `ptt`, `voice` and `admin` are mintable only by the CLI on the host, where a human is at
        a shell. Nothing this endpoint can issue presses a key or spends provider money.
    (b) Every device records `minted_by`, so what a credential issued is answerable later.
    (c) Rotating the fleet bearer revokes everything it minted — see `rotate_fleet_token` /
        `device_admin.py --revoke-minted-by`. Without that, rotation is theatre: the key
        everyone believes is dead keeps living through its children.
    (d) NO CHAINS. Only the fleet bearer may upgrade; a device token is refused even when it
        asks for a SUBSET of its own scopes. A chain means the real question is no longer "who
        issued this" but "what is the transitive closure of everything that ever could have",
        which nobody audits.
    (e) IDEMPOTENT PER LABEL: re-upgrading `quest-3` revokes the previous quest-3 token in the
        same call. Otherwise every re-pair leaves another live credential behind, and the
        revocation list stops being something anyone reads.

    Deliberately NOT a scope in the table: it is `_PUBLIC` in the route sense (no verb gates it)
    because the PRINCIPAL identity is the gate, and a verb would be misleading — there is no
    verb a device could hold that should let it mint. The refusal is explicit below.
    """
    from scripts.device_tokens import http_mintable

    principal = request.get("principal") if hasattr(request, "get") else None
    if not principal:
        return _json({"ok": False, "error": "unauthorized"}, status=401)

    # (d) no chains. Checked BEFORE anything is parsed, so a device token cannot even learn
    # whether its requested scopes would have been acceptable.
    if principal.get("id") != "legacy":
        log.warning(f"device {principal.get('id')} tried to mint; refused (no chains)")
        return _json({"ok": False, "error": "a device token may not mint another token"},
                     status=403)

    try:
        data = await request.json()
    except Exception:  # noqa: BLE001
        data = {}
    label = str((data or {}).get("label") or "").strip()
    scopes = (data or {}).get("scopes")
    if not label:
        return _json({"ok": False, "error": "label required"}, status=400)
    if not scopes:
        return _json({"ok": False, "error": "scopes required; there is no default"}, status=400)

    ok, why = http_mintable(scopes)
    if not ok:
        return _json({"ok": False, "error": why}, status=403)
    from scripts.device_tokens import PEER_LABELS, ScopeError
    from scripts.device_pair import ADMIN_PHONE_LABEL
    if label == ADMIN_PHONE_LABEL:
        # The owner's admin phone is paired and revoked from their own web session only (scripts/device_pair.py): an
        # upgrade would revoke it with no person check, no audit and no receipt. Refused BEFORE any revoke.
        return _json({"ok": False, "error": f"{label!r} is the owner's admin phone: pair it from the dashboard"},
                     status=403)
    if label in PEER_LABELS:
        # A peer label names one device minted on the host; an upgrade would revoke it and mint a token that cannot
        # call the peer's routes. Refused BEFORE any revoke.
        return _json({"ok": False, "error": f"{label!r} is a peer's label: mint it on the host"}, status=403)

    store = _device_store()
    replaced = store.revoke_label(label)            # (e)
    try:
        device_id, token = store.mint(label, scopes, minted_by=FLEET_MINTER_ID)   # (b)
    except ScopeError as e:
        return _json({"ok": False, "error": str(e)}, status=409)
    log.info(f"device/upgrade: minted {device_id} ({label}) "
             f"replacing {len(replaced)} previous token(s)")   # never log the token
    return _json({"ok": True, "device_id": device_id, "token": token,
                  "scopes": list(store.resolve(token)["scopes"]),
                  "replaced": replaced})


#: Bad pairing codes per client before /pair/exchange answers 429 for the rest of the window (gm msg_63d4be01): a
#: code is unguessable inside ten minutes, and this keeps anyone from trying.
PAIR_FAIL_LIMIT = 10
PAIR_FAIL_WINDOW_S = 600
_pair_failures: dict = {}


def _pair_client(request) -> str:
    """Who is trying codes: the last X-Forwarded-For entry when the socket is loopback (Tailscale Serve / Funnel
    proxy from 127.0.0.1 and append the real client), else the socket's own address."""
    try:
        tr = request.transport
        peer = (tr.get_extra_info("peername") or ("",))[0] if tr is not None else ""
    except Exception:  # noqa: BLE001
        peer = ""
    xff = (request.headers.get("X-Forwarded-For", "") or "").split(",")[-1].strip()
    if xff and str(peer) in ("127.0.0.1", "::1", "::ffff:127.0.0.1"):
        return _pair_key(xff)
    return _pair_key(str(peer or "unknown"))


def _pair_key(addr) -> str:
    """One limiter key per client: an IPv4-mapped address is its IPv4, and an IPv6 address counts by its /64 (one
    host's whole allocation), so rotating addresses inside it buys no fresh tries."""
    import ipaddress
    try:
        ip = ipaddress.ip_address(str(addr).strip().strip("[]"))
    except ValueError:
        return str(addr)
    if ip.version == 6 and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    if ip.version == 6:
        return str(ipaddress.ip_network(f"{ip}/64", strict=False))
    return str(ip)


def _pair_limited(client, now=None) -> bool:
    import time as _time
    now = _time.time() if now is None else now
    recent = [t for t in _pair_failures.get(client, ()) if now - t < PAIR_FAIL_WINDOW_S]
    if recent:
        _pair_failures[client] = recent
    else:
        _pair_failures.pop(client, None)
    return len(recent) >= PAIR_FAIL_LIMIT


def _pair_failed(client, now=None):
    import time as _time
    _pair_failures.setdefault(client, []).append(_time.time() if now is None else now)
    if len(_pair_failures) > 10000:                  # a flood of distinct clients never grows this without bound
        now = _time.time() if now is None else now
        for k in [k for k, ts in _pair_failures.items() if not ts or now - max(ts) >= PAIR_FAIL_WINDOW_S]:
            _pair_failures.pop(k, None)              # drop the stale first, so a flood cannot reset live counters
        if len(_pair_failures) > 10000:
            _pair_failures.clear()


async def handle_pair_exchange(request):
    """POST /pair/exchange {code} -> {base_url, token}.

    UNAUTHENTICATED by necessity: the caller has no token yet — that is precisely what it is
    asking for. The CODE is the credential, which is why it is single-use and short-lived.

    Every refusal is the SAME refusal. A spent code, an expired one and one that never
    existed all return an identical 400, so nothing here tells someone guessing which half
    of their guess was right."""
    client = _pair_client(request)
    if _pair_limited(client):
        return _json({"ok": False, "error": "too many tries; wait ten minutes"}, status=429)
    try:
        data = await request.json()
    except Exception:  # noqa: BLE001 — a malformed body is just a bad request
        data = {}
    code = str((data or {}).get("code") or "").strip()
    if not code:
        _pair_failed(client)
        return _json({"ok": False, "error": "pairing failed"}, status=400)
    store = _pairing_store()
    try:
        store.sweep()
    except Exception as e:  # noqa: BLE001 — housekeeping must never fail the exchange
        log.warning(f"pair/exchange: sweep failed: {e}")
    got = store.redeem(code)
    if not got:
        _pair_failed(client)
        return _json({"ok": False, "error": "pairing failed"}, status=400)
    if got.get("mint") is not None:
        # A code from the web panel's "pair this phone as admin" (scripts/device_pair.py): its device is minted NOW,
        # so no admin credential existed while the code was waiting. A second live phone is refused here too.
        import asyncio
        from scripts import device_pair
        token, why = await asyncio.get_event_loop().run_in_executor(None, device_pair.redeem_mint, got)
        if not token:
            return _json({"ok": False, "error": why}, status=409 if why != "pairing failed" else 400)
        got = {"base_url": got.get("base_url"), "token": token}
        asyncio.get_event_loop().run_in_executor(None, device_receipt, device_pair.paired_text())   # best effort
    log.info("pair/exchange: a pairing code was redeemed")   # never log the code or token
    # Redeeming is the device's first use: mark it seen, so a newer code for the same device never
    # treats a phone that just paired (and has not called anything else yet) as unused.
    try:
        rec = _device_store().resolve(str(got.get("token") or ""))
        if rec:
            _device_store().touch(rec["id"])
    except Exception as e:  # noqa: BLE001 — bookkeeping must never fail the exchange
        log.warning(f"pair/exchange: could not mark the device seen: {e}")
    return _json({"ok": True, "base_url": got["base_url"], "token": got["token"]})


async def handle_health(request):
    store = ApprovalStore(); store.migrate()
    return _json({"ok": True, "pending": len(store.pending_to_notify()),
                  "code_version": _code_version_stamp()})


# ---------------------------------------------------------------------------
# Active surface (voice-surface-context spec) — which OrchestraOS screen the operator
# has open. Written by the iOS app (later: web SPA), read by the arturo-proxy
# for the per-turn "OPERATOR'S SCREEN" readout + read_screen_context tool.
# ---------------------------------------------------------------------------

SURFACE_PATH = ORCH_DIR / "state" / "arturo" / "active-surface.json"
SURFACE_DEVICES = ("ios", "web", "watch")   # +watch (presence; gm-routed msg_8c52636a)
SURFACE_ROLES = ("base", "overlay", "sheet", "badge")
# Null-route defense (gm msg_ebcd9f5f (b)): a device reporting route:null (wrist-
# down resign-active, backgrounded) must not become `current` while another
# device has a NON-null route fresher than this. Mirrors
# services/arturo/surface.STALE_S (age > STALE_S is stale on the read side).
SURFACE_STALE_S = 120
SURFACE_MAX_LAYERS = 10
# Focus rule (composite-surface spec §2): top-down, first resolvable entity
# whose kind isn't a non-focus kind. Mirrors services/arturo/surface.pick_focus.
_SURFACE_NON_FOCUS_KINDS = {"voice", "arturo", "approval_count"}
_CONV_ID_RE = re.compile(r"^[A-Za-z0-9_-]{6,80}$")


def _sanitize_layer(raw):
    """One stack layer, bounded. Returns the clean dict or None if unusable."""
    if not isinstance(raw, dict):
        return None
    try:
        z = int(raw.get("z", 0))
    except (TypeError, ValueError):
        z = 0
    role = raw.get("role")
    if role not in SURFACE_ROLES:
        role = "base"
    route = raw.get("route")
    route = str(route)[:200] if route is not None else None
    hint = raw.get("hint")
    hint = str(hint)[:300] if hint else None
    ent = raw.get("entity")
    entity = None
    if isinstance(ent, dict) and ent.get("kind"):
        eid = ent.get("id")
        entity = {"kind": str(ent["kind"])[:40],
                  "id": str(eid)[:120] if eid is not None else None}
    if route is None and entity is None and hint is None:
        return None
    return {"z": z, "role": role, "route": route, "entity": entity, "hint": hint}


def _surface_focused(stack):
    """The focused {kind, id} per the §2 rule, or None."""
    for layer in sorted(stack, key=lambda l: l.get("z", 0), reverse=True):
        ent = layer.get("entity") or {}
        kind = ent.get("kind")
        if kind and kind not in _SURFACE_NON_FOCUS_KINDS:
            return ent
    return None


def _surface_current(devices, now):
    """Pick `current` from the per-device slots. Freshest updated_at wins — EXCEPT
    a null-route freshest yields to the freshest device whose route is non-null
    and no older than SURFACE_STALE_S (null-route defense). A null-route device
    with no such live peer still wins as before (single device, all-null, stale
    peer) so `current` is never stranded."""
    ranked = sorted(devices.values(), key=lambda d: d.get("updated_at", 0), reverse=True)
    freshest = ranked[0]
    if freshest.get("route") is not None:
        return freshest
    for d in ranked[1:]:
        if d.get("route") is not None and (now - d.get("updated_at", 0)) <= SURFACE_STALE_S:
            return d
    return freshest


async def handle_surface_post(request):
    if not _authorized(request):
        return _json({"ok": False, "error": "unauthorized"}, status=401)
    try:
        data = await request.json()
    except Exception:
        return _json({"ok": False, "error": "bad json"}, status=400)
    device = data.get("device")
    if device not in SURFACE_DEVICES:
        return _json({"ok": False, "error": "device must be ios|web|watch"}, status=400)

    raw_stack = data.get("stack")
    if isinstance(raw_stack, list) and raw_stack:
        stack = [l for l in (_sanitize_layer(r) for r in raw_stack[:SURFACE_MAX_LAYERS]) if l]
        stack.sort(key=lambda l: l["z"])
        focused = _surface_focused(stack)
        # Legacy readers (proxy _read_surface_line) keep seeing route/hint —
        # derived from the focused layer, else the base layer.
        src = None
        if focused:
            src = next((l for l in stack if l.get("entity") == focused), None)
        if src is None:
            src = stack[0] if stack else None
        route = src.get("route") if src else None
        hint = src.get("hint") if src else None
    else:
        # Legacy flat {route, hint} — validated as before, wrapped as one base layer.
        route = data.get("route")
        if route is not None:
            route = str(route)[:200]
            if not route.startswith("/"):
                return _json({"ok": False, "error": "route must start with /"}, status=400)
        hint = data.get("hint")
        hint = str(hint)[:300] if hint else None
        stack = ([{"z": 0, "role": "base", "route": route, "entity": None, "hint": hint}]
                 if route else [])
        focused = None

    _record_surface(device, route, hint, stack, focused, data.get("conv_id"))
    return _json({"ok": True})


_SURFACE_PRIVATE_CONVS = {}   # conv_id -> when it was found private: a call never goes back to ordinary


def _surface_call_private(conv_id):
    """True when a live call's page must not be kept (private, or its status unknown now). A private answer is
    remembered for the call (one marker read per page frame until then); the call-ended writer removes any line
    a frame wrote before the marker said so."""
    import time
    if conv_id in _SURFACE_PRIVATE_CONVS:
        return True
    state = _call_privacy(conv_id, None)
    if state == "private":
        now = time.time()
        for k, at in list(_SURFACE_PRIVATE_CONVS.items()):
            if now - at > 6 * 3600:
                _SURFACE_PRIVATE_CONVS.pop(k, None)
        _SURFACE_PRIVATE_CONVS[conv_id] = now
    return state != "ordinary"


def _record_surface(device, route, hint, stack, focused, conv_id=None, cards=None):
    """Write one device's slot of active-surface.json (+ the call's sidecar). Shared by POST /surface
    and the browser's live call, which reports its page over the call socket. `cards`, already
    clipped (_screen_cards), rides in the slot for the voice brain's readout; absent = none."""
    import hashlib
    import time
    now = time.time()
    try:
        doc = json.loads(SURFACE_PATH.read_text())
        if not isinstance(doc, dict) or not isinstance(doc.get("devices"), dict):
            doc = {"devices": {}}
    except (OSError, ValueError):
        doc = {"devices": {}}
    doc["devices"][device] = {"route": route, "hint": hint, "device": device,
                              "stack": stack, "focused": focused, "updated_at": now,
                              **({"cards": cards} if cards else {})}
    doc["current"] = _surface_current(doc["devices"], now)
    SURFACE_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = SURFACE_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(doc, indent=1))
    os.replace(tmp, SURFACE_PATH)

    # Surface-event sidecar (§4.2): while an Arturo call is live the app sends
    # the ElevenLabs conv_id; events append to the sidecar keyed like the
    # client journal (vc_client_<sha1[:12]>) — the mid-call buffer, folded into
    # the record at finalize. Bad conv_id -> surface still recorded, no sidecar.
    # A private call (private_scope.py) keeps no sidecar: its pages are not folded into any record. Unknown skips too.
    if conv_id and stack and _CONV_ID_RE.match(str(conv_id)) and not _surface_call_private(str(conv_id)):
        key = hashlib.sha1(str(conv_id).encode()).hexdigest()[:12]
        side = VOICE_CALLS_DIR / f"vc_client_{key}.surface.jsonl"
        try:
            VOICE_CALLS_DIR.mkdir(parents=True, exist_ok=True)
            with side.open("a") as fh:
                fh.write(json.dumps({"ts": now, "device": device,
                                     "focused": focused, "stack": stack}) + "\n")
        except OSError:
            pass  # sidecar is best-effort; SEE state already persisted


_WEB_ENTITY_KINDS = {"agents": "agent", "approvals": "approval", "projects": "project", "history": "approval"}


def _screen_cards(raw):
    """The cards on screen, rebuilt by the same rules (and size limits) as a text turn's
    context.cards (services/arturo/screen_cards.pick_cards; contract/notes/arturo-screen-context.md).
    None when there are none, or the record is not a cards record, or the reader is missing."""
    if raw is None:
        return None
    try:
        from services.arturo.screen_cards import pick_cards
    except Exception:  # noqa: BLE001 — no reader, no cards: the page alone still goes through
        return None
    try:
        picked = pick_cards(raw)
    except Exception:  # noqa: BLE001
        return None
    return picked if picked and picked.get("cards") else None


def _record_web_call_surface(route, focused_entity, conv_id=None, cards=None):
    """The dashboard's page during a live call ({route, focusedEntity:"kind:id", cards?} from the call
    socket) as the `web` device's surface, so the voice brain's screen readout and read_screen_context
    see it like the phone's, the cards on screen included. Bounded and validated like POST /surface; a
    bad route is ignored."""
    if not isinstance(route, str) or not route.startswith("/"):
        return False
    route = route[:200]
    entity = None
    if isinstance(focused_entity, str) and ":" in focused_entity:
        kind, _, eid = focused_entity.partition(":")
        kind = _WEB_ENTITY_KINDS.get(kind, kind)
        if kind and eid:
            entity = {"kind": kind[:40], "id": eid[:120]}
    hint = f"viewing {entity['kind']} {entity['id']}" if entity else None
    stack = [{"z": 0, "role": "base", "route": route, "entity": entity, "hint": hint}]
    _record_surface("web", route, hint, stack, _surface_focused(stack), conv_id,
                    cards=_screen_cards(cards))
    return True


# ---------------------------------------------------------------------------
# SSE events (spec §7.3 P2) — push "something changed" signals so the app can
# refresh instantly while foregrounded instead of riding the 5s poll. The
# stream carries CHANGE DIGESTS only (pending ids + voice-call ids), never row
# data — clients refetch through the normal endpoints. Polling remains the
# backstop; this endpoint failing must never take anything down with it.
# ---------------------------------------------------------------------------

EVENTS_TICK_S = 2.0        # digest check cadence
EVENTS_KEEPALIVE_S = 15.0  # comment frame so funnel/NAT never idles us out
_EVENTS_STOP_KEY = None


def _events_stop_key():
    """The app's own shutdown signal for /events streams (an aiohttp AppKey, made on first use:
    aiohttp is imported lazily here). Per app, never per process: a test or a second app in the
    same process keeps its streams when another app stops."""
    global _EVENTS_STOP_KEY
    if _EVENTS_STOP_KEY is None:
        import asyncio
        from aiohttp import web
        _EVENTS_STOP_KEY = web.AppKey("events_stop", asyncio.Event)
    return _EVENTS_STOP_KEY


async def _events_on_shutdown(app):
    """An open /events stream (the phone keeps one) must never hold the SIGTERM drain: without
    this a restart stopped half way on 2026-10-22, the gateway refusing connections until killed."""
    stop = app.get(_events_stop_key())
    if stop is not None:
        stop.set()


class _EventsStopped(Exception):
    pass


# Live permission prompts were not in the digest, so a prompt appearing reached other surfaces only on
# their next poll. One process-wide cache of the scan, shared by every open stream (N phones are not N
# scans). Measured on the reference box: ~0.2 s per uncached scan of 8 sessions, so a 2 s period.
_PERM_IDS_CACHE_S = 2.0
_PERM_IDS_CACHE = {"at": 0.0, "ids": ""}
_PERM_IDS_LOCK = _threading.Lock()


def _perm_ids_cached() -> str:
    import time as _time
    with _PERM_IDS_LOCK:
        if _time.time() - _PERM_IDS_CACHE["at"] < _PERM_IDS_CACHE_S:
            return _PERM_IDS_CACHE["ids"]
        try:
            ids = ",".join(sorted(str(r.get("id")) for r in _perm_pseudo_rows() if r.get("id")))
        except Exception:  # noqa: BLE001 — fail-open: no permission segment this time
            ids = ""
        _PERM_IDS_CACHE.update(at=_time.time(), ids=ids)
        return ids


def _attention_armed() -> bool:
    try:
        import approval_schema
        import attention_store
        return bool(approval_schema.armed(attention_store.MIGRATION_ID))
    except Exception:  # noqa: BLE001
        return False


def _attention_rev() -> int:
    """The attention store's change counter, 0 when unarmed or unreadable (never breaks the digest)."""
    try:
        import approval_schema
        import attention_store
        if not approval_schema.armed(attention_store.MIGRATION_ID):
            return 0
        st = AttentionStore()
        st.armed = True                    # read only: no DDL on a 2 s cadence
        return int(st.rev())
    except Exception:  # noqa: BLE001
        return 0


def _events_digest(store):
    """Cheap change fingerprint: pending approval ids + live voice-call ids.
    (Agent liveness intentionally excluded — the fleet scan is heavy and the
    Agents tab already has its own 5s cadence.)"""
    pend = ",".join(sorted(r["id"] for r in store.pending_to_notify()))
    # §3 SSE: a draft saved on the watch pings the phone — carry qnr draft_rev so
    # the digest changes on every draft write. KEPT IN ITS OWN SEGMENT so the
    # pending-approvals count (digest.split('|')[0]) stays approvals-only.
    qnrs = ""
    try:
        qstore = QuestionnaireStore(); qstore.migrate()
        qnrs = ",".join(f"{q['id']}:{q['status']}:{q['draft_rev']}"
                        for q in sorted(qstore.list_pending(), key=lambda r: r["id"]))
    except Exception:
        pass
    calls = []
    try:
        for p in sorted(VOICE_CALLS_DIR.glob("vc_*.json")):
            try:
                c = json.loads(p.read_text())
                calls.append(f"{p.stem}:{c.get('status')}:{len(c.get('turns') or [])}")
            except (OSError, ValueError):
                continue
    except OSError:
        pass
    # Attention (part 1): its change counter, then the live permission prompt ids. Appended segments, so
    # digest.split('|')[0] (the pending count) means what it always did.
    base = pend + "|" + ",".join(calls) + "|" + qnrs
    if not _attention_armed():
        return base                    # unarmed: the digest (and its cost) exactly as before part 1
    return base + "|" + str(_attention_rev()) + "|" + _perm_ids_cached()


async def handle_events(request):
    import asyncio, time
    from aiohttp import web
    if not _authorized(request):
        return _json({"ok": False, "error": "unauthorized"}, status=401)
    resp = web.StreamResponse(headers={
        "Content-Type": "text/event-stream",
        "Cache-Control": "no-cache",
        "X-Accel-Buffering": "no",
        "Connection": "keep-alive",
    })
    await resp.prepare(request)
    store = ApprovalStore(); store.migrate()
    stop = request.app.get(_events_stop_key())

    async def until_stop(aw):
        """`aw`, unless shutdown starts first: a digest still in the executor or a write blocked
        on a slow client must not hold the drain either, so every wait races the app's stop."""
        task = asyncio.ensure_future(aw)
        if stop is None:
            return await task
        waiter = asyncio.ensure_future(stop.wait())
        try:
            await asyncio.wait({task, waiter}, return_when=asyncio.FIRST_COMPLETED)
            if task.done():
                return task.result()
            raise _EventsStopped()
        finally:
            # Never leave either behind (a client gone mid-wait cancels this handler; a stop
            # waiter left pending would live as long as the app), and collect a loser's error.
            for f in (task, waiter):
                if not f.done():
                    f.cancel()
            await asyncio.gather(task, waiter, return_exceptions=True)

    last = None
    last_beat = 0.0
    seen_seq = 0                                  # the first frame carries the deliveries still shown
    last_tray = None                              # _tray_key of the tray fingerprint last sent
    # A listener for the tray fingerprint while this stream is open (_tray_has_listeners). A client refetches GET
    # /away/tray on connect and reconnect: this first frame carries the fingerprint as it stands, if any.
    _events_listeners["n"] += 1
    try:
        while not (stop is not None and stop.is_set()):
            digest = await until_stop(asyncio.get_event_loop().run_in_executor(None, _events_digest, store))
            now = time.time()
            seq, went = _steer_delivered_since(seen_seq, now=now)
            if last is not None and digest != last:
                _tray_fp_stale()                  # a card came or went: the tray may have changed
            tray_fp = _tray_fp_current()
            tray_key = _tray_key(tray_fp)
            if digest != last or went or tray_key != last_tray:
                changed = digest != last
                last = digest
                seen_seq = seq
                last_tray = tray_key
                pending_n = digest.split("|", 1)[0]
                n = len(pending_n.split(",")) if pending_n else 0
                try:
                    attention_rev = int(digest.split("|")[3])
                except (IndexError, ValueError):
                    attention_rev = 0          # an older digest shape: fail-open
                payload = {'changed': changed, 'pending': n, 'ts': now, 'attention_rev': attention_rev}
                if went:
                    # Queued messages that went (ids and times, never words): the Queued chip under each goes.
                    payload['delivered'] = [{"session": it["session"], "message_id": it["message_id"], "at": it["at"]}
                                            for it in went]
                if tray_fp:
                    # The Now tray's fleet-wide fingerprint: a client refetches GET /away/tray when top_id, count or
                    # card_fold differs from what it drew (contract now-tray addendum: push, never a poll).
                    payload['tray'] = tray_fp
                await until_stop(resp.write(f"data: {json.dumps(payload)}\n\n".encode()))
                last_beat = now
            elif now - last_beat >= EVENTS_KEEPALIVE_S:
                await until_stop(resp.write(b": keepalive\n\n"))
                last_beat = now
            if digest != last or last_beat == 0.0:
                last_beat = now
            await until_stop(asyncio.sleep(EVENTS_TICK_S))
    except _EventsStopped:
        pass   # the gateway is shutting down
    except (ConnectionResetError, asyncio.CancelledError):
        pass   # client went away — normal lifecycle, not an error
    finally:
        _events_listeners["n"] -= 1
    return resp


# ---------------------------------------------------------------------------
# Questionnaires (native questionnaire system spec §3) — the CONTAINER of N
# grouped questions. Fully additive: approvals/menus/completions untouched.
# ---------------------------------------------------------------------------

_RISK_SCORE = {"high": 40, "medium": 30, "low": 20}
_REVERSIBILITY_SCORE = {"irreversible": 15, "hard": 8}


def _sort_queue(rows):
    """Order a queue in place: priority_score descending, ties NEWEST first.

    Ties were oldest-first until 2026-10-08. The phone app (build 258) orders equal-score
    cards newest-first, as the operator approved, while the watch renders this server
    order as-is, so the two surfaces disagreed on ties (P4: watch and phone in tandem).
    Ties are rare by construction: the age term above is continuous, so two rows tie only
    when posted within about two minutes of each other with equal grades, or when both are
    older than 90 hours. Two stable sorts, because created_at is an ISO string and cannot
    be negated."""
    rows.sort(key=lambda r: r.get("created_at") or "", reverse=True)
    rows.sort(key=lambda r: -(r.get("priority_score") or 0))
    return rows


def _priority_score(row):
    """Server-side priority_score (spec §3.1, R8) shared by ALL kinds — the ONE
    brain replacing the app's client-side triageRank:
      urgency*30 + risk{high:40,medium:30,low:20,none:10}
      + reversibility{irreversible:+15,hard:+8}
      + kind{menu:+5,questionnaire:+5}   (a parked agent is blocked-waiting)
      + min(15, age_hours/6)             (slow age boost — old items surface, never expire)
    Ties -> newest first (the sort key in _sort_queue, not the score)."""
    from datetime import datetime as _dt, timezone as _tz
    score = int(row.get("urgency") or 0) * 30
    score += _RISK_SCORE.get(row.get("risk_level"), 10)
    score += _REVERSIBILITY_SCORE.get(row.get("reversibility"), 0)
    if row.get("kind") in ("menu", "questionnaire", "permission"):
        score += 5
    try:
        age_s = (_dt.now(_tz.utc) - _dt.fromisoformat(row["created_at"])).total_seconds()
        age_h = age_s / 3600.0
        score += min(15, age_h / 6)
        # Interactive Recency Elevator: fresh cards created in the last 2h jump to the
        # front of the operator's Watch/iPhone queue (+100) so real-time turn actions are never
        # occluded by stale days-old questionnaires or backlog items.
        if age_s < 7200:
            score += 100
    except (ValueError, TypeError, KeyError):
        pass
    # §2 snooze floor (SERVER spec, the operator Q2): a snoozed human_task sinks BELOW
    # every fresh card but never disappears (stays status='pending'). This is the
    # ONE ordering brain honored on phone AND watch. Additive & behavior-
    # preserving: fires ONLY for a human_task whose snoozed_until is still in the
    # future; every other row/kind scores exactly as today.
    su = row.get("snoozed_until")
    if row.get("kind") == "human_task" and su:
        try:
            if _dt.fromisoformat(su) > _dt.now(_tz.utc):
                score -= 1000   # sink below fresh cards, stays visible
        except (ValueError, TypeError):
            pass
    return round(score, 2)


def _qnr_pseudo_row(row):
    """Additive pseudo-row for /pending-approvals (spec §4.1) — the ONE card
    appears in the existing queue; old clients ignore the unknown kind."""
    return {
        "id": row["id"], "kind": "questionnaire",
        "from_agent": row["from_agent"], "question": row["title"],
        "options": [], "created_at": row["created_at"],
        "summary": row.get("summary"), "feature": row.get("feature"),
        "questionnaire": {"question_count": row["question_count"],
                          "answered_count": row.get("answered_count", 0),
                          "draft_rev": row["draft_rev"]},
        "priority_score": _priority_score({**row, "kind": "questionnaire"}),
    }


def _validate_qnr_answer(question, option_n, answer_text):
    """Per-question §1a validation of ONE provided answer (draft or submit delta).
    Partial/empty is fine (draft) — this only rejects INVALID shapes. Error str/None."""
    if answer_text is not None and len(answer_text) > ANSWER_TEXT_MAX:
        return f"answer_text exceeds {ANSWER_TEXT_MAX} chars"
    if question.get("kind") == "free_text":
        if option_n is not None:
            return "free_text question takes no option_n"
        return None
    menu = question.get("menu") or {}
    opts = menu.get("options") or []
    if option_n is None:
        # the operator ruling 2026-08-14 (text-is-a-valid-answer): answer_text ALONE is a
        # complete answer on ANY question, regardless of the menu's option shapes.
        # Questionnaires are ledger-native (no TUI keypress to route through), so
        # no free_text-class option is required. (P0: Q7 text-only 400'd here.)
        return None
    if not isinstance(option_n, str) or not option_n.isdigit():
        return "option_n must be a stringified digit"
    opt = next((o for o in opts if o.get("n") == option_n), None)
    if opt is None:
        return f"option_n {option_n} does not match a captured option"
    ik = opt.get("input_kind") or "direct"
    if ik == "chat":
        return "chat options are excluded from questionnaires"
    if ik == "free_text" and not answer_text:
        return "answer_text required for a free_text option"
    return None


def _validate_qnr_delta(questions, answers, allow_skip=False):
    """Validate every provided answer against its question. Error str/None.

    At submit (allow_skip) a question may be sent as {"skipped": true}: the person chose to leave it
    unanswered. Any question can be skipped, required or not (a questionnaire is
    accepted without every question answered; `required` only blocks a question simply LEFT OUT by
    an app that sends no skips), and a skip carries no answer. What counts as answered enough is
    checked by the store, against the draft merged with this delta."""
    qbyn = {q["n"]: q for q in questions}
    for n, a in (answers or {}).items():
        try:
            q = qbyn.get(int(n))
        except (TypeError, ValueError):
            return f"bad question index {n!r}"
        if not q:
            return f"no question {n}"
        if not isinstance(a, dict):
            return f"q{n}: answer must be an object"
        if "skipped" in a:
            if not allow_skip:
                return f"q{n}: a skip is sent with the submit, not a draft"
            if a.get("skipped") is not True:
                return f"q{n}: skipped must be true"
            if a.get("option_n") is not None or (a.get("answer_text") or "").strip():
                return f"q{n}: a skipped question cannot carry an answer"
            continue
        opt = a.get("option_n")
        txt = a.get("answer_text")
        txt = str(txt).strip() if txt is not None else None
        err = _validate_qnr_answer(q, opt, txt)
        if err:
            return f"q{n}: {err}"
    return None


async def handle_questionnaires(request):
    if not _authorized(request):
        return _json({"ok": False, "error": "unauthorized"}, status=401)
    store = QuestionnaireStore(); store.migrate()
    rows = store.list_pending()
    for r in rows:
        r["priority_score"] = _priority_score({**r, "kind": "questionnaire"})
    _sort_queue(rows)
    out = [{"id": r["id"], "title": r["title"], "from_agent": r["from_agent"],
            "question_count": r["question_count"], "answered_count": r["answered_count"],
            "draft_rev": r["draft_rev"], "created_at": r["created_at"],
            "feature": r.get("feature"), "urgency": r["urgency"],
            "priority_score": r["priority_score"]} for r in rows]
    return _json({"ok": True, "questionnaires": out})


async def handle_questionnaire_detail(request):
    if not _authorized(request):
        return _json({"ok": False, "error": "unauthorized"}, status=401)
    store = QuestionnaireStore(); store.migrate()
    qid, many = _resolve_card_id(store.db_path, "questionnaires", request.match_info["id"])
    if many:
        return _json({"ok": False, "error": "more than one questionnaire has that id", **_many_ids(many)}, status=409)
    d = store.get(qid) if qid else None
    if not d:
        return _json({"ok": False, "error": "not found"}, status=404)
    return _json({"ok": True, "questionnaire": d})


async def handle_questionnaire_draft(request):
    if not _authorized(request):
        return _json({"ok": False, "error": "unauthorized"}, status=401)
    qid = request.match_info["id"]
    try:
        data = await request.json()
    except Exception:
        return _json({"ok": False, "error": "bad json"}, status=400)
    answers = data.get("answers") or {}
    store = QuestionnaireStore(); store.migrate()
    d = store.get(qid)
    if not d:
        return _json({"ok": False, "error": "not found"}, status=404)
    if d["status"] != "pending":
        return _json({"ok": False, "error": f"questionnaire already {d['status']}"}, status=400)
    err = _validate_qnr_delta(d["questions"], answers)
    if err:
        return _json({"ok": False, "error": err}, status=400)
    r = store.save_draft(qid, answers, base_rev=data.get("base_rev"),
                         surface=data.get("surface"))
    if r is None:
        return _json({"ok": False, "error": "not found"}, status=404)
    if r.get("error"):
        return _json({"ok": False, "error": r["error"]}, status=400)
    return _json({"ok": True, "draft_rev": r["draft_rev"], "conflicts": r["conflicts"]})


async def handle_questionnaire_submit(request):
    if not _authorized(request):
        return _json({"ok": False, "error": "unauthorized"}, status=401)
    qid = request.match_info["id"]
    try:
        data = await request.json()
    except Exception:
        data = {}
    answers = (data or {}).get("answers") or {}
    store = QuestionnaireStore(); store.migrate()
    d = store.get(qid)
    if not d:
        return _json({"ok": False, "error": "not found"}, status=404)
    if not isinstance(answers, dict):
        return _json({"ok": False, "error": "answers must be an object keyed by question number"}, status=400)
    err = _validate_qnr_delta(d["questions"], answers, allow_skip=True)
    if err:
        return _json({"ok": False, "error": err}, status=400)
    r = store.submit(qid, answers, surface=(data or {}).get("surface"))
    if r is None:
        return _json({"ok": False, "error": "not found"}, status=404)
    if r.get("applied"):
        try:
            import asyncio
            row = store.get(qid)
            await asyncio.get_event_loop().run_in_executor(
                None, questionnaire_resume.deliver, row, store)
        except Exception as e:  # noqa: BLE001 — answers are durable even if resume hiccups
            print(f"[watch_gateway] qnr deliver failed for {qid}: {e}", file=sys.stderr)
        _schedule_card_chat_notice(qid, data.get("chat_seat") if isinstance(data, dict) else None,
                                   author=d.get("from_agent") or "")
        return _json({"ok": True, "applied": True, "id": qid})
    body = {"ok": True, "applied": False, "id": qid}
    if "missing" in r:
        body["missing"] = r["missing"]
    if r.get("nothing_answered"):
        return _json({"ok": False, "applied": False, "id": qid,
                      "error": "nothing answered: answer at least one question"}, status=400)
    if "status" in r:
        body["status"] = r["status"]
    return _json(body)


async def handle_questionnaire_discard(request):
    if not _authorized(request):
        return _json({"ok": False, "error": "unauthorized"}, status=401)
    qid = request.match_info["id"]
    store = QuestionnaireStore(); store.migrate()
    d = store.get(qid)
    if not d:
        return _json({"ok": False, "error": "not found"}, status=404)
    ok = store.discard(qid)
    if ok:
        try:
            import asyncio
            row = store.get(qid)
            await asyncio.get_event_loop().run_in_executor(
                None, questionnaire_resume.deliver_discarded, row, store)
        except Exception as e:  # noqa: BLE001
            print(f"[watch_gateway] qnr discard-notify failed for {qid}: {e}", file=sys.stderr)
    return _json({"ok": True, "applied": ok, "id": qid})


# Where a dismiss may say it came from, PER EDGE (R7d, the same split as _gateway_answer_tags): a device token
# is the watch or the phone and may only claim one of those; the fleet bearer is the API (web / chat), the Quest
# gateway or an agent's CLI and may only claim one of those. Provenance only: a surface NEVER gates authorization.
DISCARD_SURFACES_DEVICE = ("watch", "phone")
DISCARD_SURFACES_FLEET = ("web", "chat", "quest", "gateway", "agent_cli")
DISCARD_SURFACES = DISCARD_SURFACES_DEVICE + DISCARD_SURFACES_FLEET
DISMISS_ON_THE_PANE = "dismiss it on the pane"


def _pane_readable(session):
    """'gone' | 'unreadable' | 'ok' for the session a menu bridge row names, read from tmux itself: 'gone' when tmux
    has no such session (a retired seat: nothing can be on its screen), 'unreadable' when the session exists but its
    visible screen could not be captured (the capture failed or timed out, which returns None, never raises), else
    'ok'. The menu reader below only runs on 'ok', so a failed capture is never mistaken for an empty screen."""
    if not session:
        return "gone"
    try:
        if _tmux("has-session", "-t", f"={session}").returncode != 0:
            return "gone"
        return "ok" if _capture_pane(session, lines=0) is not None else "unreadable"
    except Exception as e:  # noqa: BLE001 — tmux itself failing (a timeout) is not an empty screen
        print(f"[watch_gateway] discard: could not read {session}'s pane: {e!r}", file=sys.stderr)
        return "unreadable"


def _on_screen_menu(row):
    """'on' | 'off' | 'unreadable' for a menu bridge row: whether its menu is STILL on the agent's screen. Only the
    bridge's own rows (origin 'menu_bridge') are looked at; a headless seat's card and an agent's written decision are
    always 'off'. 'on' = the pane's current menu matches the row's question (_ledger_menu_matches, version-tolerant);
    'off' = the pane shows nothing or another menu, or tmux has no such session any more (dismissing is right, and
    what reconcile_orphans would do; a retired seat's card stays dismissable); 'unreadable' = the session exists but
    its screen could not be captured (_pane_readable: a failed or timed-out capture returns None, it never raises), or
    the menu reader itself failed: NOT evidence the menu is gone, the same stance reconcile_orphans takes, so the
    caller refuses rather than tells the agent to stop waiting. Reads the pane (ps + tmux capture): call it off the
    event loop."""
    if row.get("origin") != "menu_bridge":
        return "off"
    session = row.get("session") or row.get("from_agent")
    readable = _pane_readable(session)
    if readable == "gone":
        return "off"
    if readable == "unreadable":
        return "unreadable"
    try:
        # what the pane SHOWED (a filled card's question_visible), never a longer filled text: containment
        # against the full question would call a shorter later question the same menu
        shown = _pane_question(_menu(row)) or row.get("question")
        return "on" if _ledger_menu_matches(session, shown) else "off"
    except Exception as e:  # noqa: BLE001 — a menu reader that cannot run (its module failed to load) is not an empty screen
        log.warning(f"discard: the menu reader failed for {row.get('id')} ({session}): {e!r}; answering unreadable")
        return "unreadable"


def discard_fields(data):
    """The optional body of POST /approvals/{id}/discard. The client's word counts for ONE thing: `reason`
    (a trimmed string, capped at 500 characters) and the surface HINT it is checked against the edge's set in
    discard_provenance. `by` is never read: who dismissed is the authenticated principal's word (R7d), the same
    rule _gateway_answer_tags applies to answered_by. Anything else in the body is ignored."""
    out = {"surface": None, "reason": None}
    if not isinstance(data, dict):
        return out
    for k, cap in (("surface", 32), ("reason", 500)):
        v = data.get(k)
        if isinstance(v, str) and v.strip():
            out[k] = v.strip()[:cap]
    return out


def discard_provenance(request, surface_hint):
    """(surface, by, device) for a dismiss, derived from the AUTHENTICATED principal, never the body (R7d).

    `by` is 'operator': the bearer (fleet or device) authenticates the operator, exactly as _gateway_answer_tags
    rules for answered_by; a client that could name `by` could claim the operator dismissed its own card. The
    surface hint is accepted only from the edge's own set: a device may say watch|phone (else watch), the fleet
    bearer web|chat|quest|gateway|agent_cli (else gateway), so neither edge can record itself as the other. The
    device is the principal's "<id>:<label>" (_answer_device), None for the fleet bearer."""
    device = _answer_device(request)
    allowed, dflt = (DISCARD_SURFACES_DEVICE, "watch") if device else (DISCARD_SURFACES_FLEET, "gateway")
    surface = surface_hint if surface_hint in allowed else dflt
    return surface, "operator", device


async def handle_approval_discard(request):
    """R8: guarded pending->discarded for approvals/decisions (the questionnaire
    discard's sibling). Saves to history + fires ONE honest notify to the emitter
    so a parked agent never waits forever on a dismissed ask. Takes EVERY card kind
    (approval, human_task, menu; operator order 2026-11-25) and an optional body
    {surface, reason}. Every dismiss through here leaves the history line (where / who,
    and why when given) with where and who from the principal (discard_provenance), so
    a body-less dismiss (iOS today) and a web dismiss record the same act the same way.
    A menu that is ON an agent's screen (_on_screen_menu) is refused with 423: it is
    dismissed with Escape on the pane (/agent-key), so the pane and the card agree;
    marking it discarded here would tell the agent not to wait while its pane still
    shows the menu. 423, not 409: the web client reads 409 as "already answered".
    A missing, empty or non-JSON body is a dismiss with no reason."""
    if not _authorized(request):
        return _json({"ok": False, "error": "unauthorized"}, status=401)
    rid = request.match_info["id"]
    try:
        fields = discard_fields(await request.json()) if request.can_read_body else discard_fields(None)
    except Exception:  # noqa: BLE001 — an empty or non-JSON body is a dismiss with no reason
        fields = discard_fields(None)
    store = ApprovalStore(); store.migrate()
    row = store.get(rid)
    if not row:
        return _json({"ok": False, "error": "not found"}, status=404)
    if row.get("status") == "pending" and row.get("origin") == "menu_bridge":
        import asyncio
        screen = await asyncio.get_event_loop().run_in_executor(None, _on_screen_menu, row)   # ps + tmux: off the loop
        agent = row.get("from_agent") or "the agent"
        if screen == "on":
            return _json({"ok": False, "id": rid, "agent": row.get("from_agent"),
                          "error": f"This menu is on {agent}'s screen: {DISMISS_ON_THE_PANE} (Escape), which closes this card too.",
                          "why": "the pane still shows this menu; a dismiss here would tell the agent not to wait while "
                                 "its screen still waits on it. Escape through /agent-key closes both together."},
                         status=423)
        if screen == "unreadable":
            return _json({"ok": False, "id": rid, "agent": row.get("from_agent"),
                          "error": f"Could not check {agent}'s screen for this menu: try again in a moment.",
                          "why": "the pane could not be read, which is not proof the menu is gone; a dismiss would tell "
                                 "the agent not to wait while its screen may still wait on it."},
                         status=423)
    surface, by, device = discard_provenance(request, fields["surface"])
    import approval_schema as _AS
    now = _AS._now()                      # one clock: the summary's line and the mail's are the same string
    line = _AS.dismiss_line(now, surface, by, fields["reason"])
    ok = store.discard(rid, surface=surface, by=by, reason=fields["reason"], device=device, now=now)
    if ok:
        try:
            import asyncio
            row = store.get(rid)
            await asyncio.get_event_loop().run_in_executor(
                None, approval_resume.deliver_discarded, row, store, line)
        except Exception as e:  # noqa: BLE001 — the discard is durable even if the notify hiccups
            print(f"[watch_gateway] approval discard-notify failed for {rid}: {e}", file=sys.stderr)
    return _json({"ok": True, "applied": ok, "id": rid})


def _live_token_from_request(request) -> str:
    """Extract the /live bearer: `Authorization: Bearer` is preferred (what
    api/src/routes/voice-live.ts's browser proxy sends, security review
    commit 4840bf6247 — the token must never sit in a URL/query string that
    could land in an access log). The legacy `?token=` query param still
    works additively (the iOS client may depend on it; removal is a later
    gm/OB decision after verifying that client) but logs a one-line
    deprecation notice whenever it's actually the path used."""
    auth_header = request.headers.get("Authorization", "")
    if auth_header.startswith("Bearer "):
        return auth_header[7:].strip()
    token = request.query.get("token") or ""
    if token:
        print("[watch_gateway] DEPRECATED: /live authenticated via ?token= query "
              "param — migrate the caller to Authorization: Bearer", file=sys.stderr)
    return token


LIVE_NOT_NOW = "Live calls aren't available right now"
LIVE_NOT_YET = "Live calls aren't available with this voice provider yet"
_LIVE_REASON = {"reason": None}       # why the last _live_engine() answered None, in plain words
_AGENT_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")


async def _live_engine():
    """Arturo's /health live_engine: "relay" (GPT-Live) | "gemini" | None. Arturo decides from the server-wide
    voice provider alone; the gateway never picks an engine itself. Unreachable Arturo -> None (refused with
    a plain reason), never Gemini on its own."""
    import aiohttp
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=3)) as s:
            async with s.get(_loopback("ORCHESTRA_ARTURO_PORT", 5071) + "/health") as r:
                h = await r.json(content_type=None)
    except Exception as e:  # noqa: BLE001
        log.warning(f"/live: arturo health unreachable, refusing: {e!r}")
        _LIVE_REASON["reason"] = LIVE_NOT_NOW
        return None
    engine = h.get("live_engine") if isinstance(h, dict) else None
    if engine in ("relay", "gemini"):
        _LIVE_REASON["reason"] = None
        return engine
    _LIVE_REASON["reason"] = (h.get("live_reason") if isinstance(h, dict) else None) or LIVE_NOT_YET
    return None


async def handle_gemini_live(request):
    """Gemini 2.5 Flash Native Audio Multimodal Live WebSocket gateway.
    Streams 16kHz PCM audio up from iOS mic, 24kHz PCM down to speaker.
    Supports voice selection (?voice=Fenrir|Charon|Puck|Orus|Aoede|Kore)."""
    from aiohttp import web
    token = _live_token_from_request(request)
    expected = gateway_token()
    if not token or not expected or not hmac.compare_digest(token, expected):
        return web.Response(status=401, text="unauthorized")

    voice = request.query.get("voice", "Fenrir")
    # ?agent=<id>: the agent the call is with (agreed with the API's voice-live route). Its own voice is used;
    # absent -> Arturo's own call, the server voice. A malformed id is refused before the upgrade.
    agent = (request.query.get("agent") or "").strip() or None
    if agent is not None and not _AGENT_ID.fullmatch(agent):
        return web.Response(status=400, text="bad agent id")
    ws = web.WebSocketResponse()
    await ws.prepare(request)

    try:
        engine = await _live_engine()
        if engine is None:
            await ws.send_json({"event": "error", "reason": _LIVE_REASON.get("reason") or LIVE_NOT_YET})
            await ws.close()
            return ws
        if engine == "relay":
            # No Gemini key, GPT-Live chosen: the same browser contract over the watch's stream relay.
            from services.arturo.relay_live_bridge import RelayLiveSession
            from scripts import arturo_stamp
            secret = arturo_stamp.ensure(_data_dir())
            headers = {"X-Arturo-Principal": "fleet", arturo_stamp.HEADER: secret} if secret else {}
            await RelayLiveSession(ws, ARTURO_PTT_STREAM_BASE, headers, voice=voice,
                                   on_surface=_record_web_call_surface,
                                   **({"agent": agent} if agent else {})).run()
            return ws
        live_session_cls = GeminiLiveSession
        if live_session_cls is None:
            from services.arturo.gemini_live_bridge import GeminiLiveSession as live_session_cls
        # The token check above admits ONLY the fleet bearer, so the call's caller is "fleet" (G1').
        session = live_session_cls(ws, voice_name=voice, principal="fleet")
        await session.run()
    except Exception as e:
        print(f"[watch_gateway] gemini live session error: {e}", file=sys.stderr)
    return ws


# ---- GET /terminal/ws: the live terminal relay (the Mac's Dev mode) ---------------------------------
# The API serves the web's terminal on /ws/terminal (node-pty, `tmux attach -f ignore-size`) behind a
# browser-origin check only, loopback-only. A native app holds one base and one bearer (this gateway),
# so this route is its way in: refuse before the upgrade, connect upstream as the local API's
# credentialed local peer (never with the client's bearer), then pass frames verbatim both ways (text = keystrokes or the resize JSON,
# binary = bytes). It is a shell into a seat, hence: paired device token with admin, a session that
# GET /agents lists, no Funnel / off-tailnet peer, one socket per (device, session), a gateway-wide cap,
# an idle close, and an operator-actions ledger row at open and close that never carries a keystroke.
TERMINAL_HEARTBEAT_S = 20.0
TERMINAL_IDLE_S = 60 * 60.0          # the web has no idle close; 10 min would cut a reader off
TERMINAL_MAX_SESSIONS = 8
TERMINAL_MAX_MSG = 1 << 20
TERMINAL_SESSION_RE = re.compile(r"^[A-Za-z0-9_-]{1,80}$")
_TERMINAL_SESSIONS: dict = {}        # (device id, session) -> 1; reserved BEFORE any await
_TERMINAL_LIVE: set = set()          # (device ws, upstream ws) pairs being relayed


def _terminal_known_sessions():
    """The tmux sessions GET /agents lists (compute_agents): the only names a terminal may attach to.
    Never an arbitrary tmux name; a listing that fails names nothing."""
    try:
        rows = compute_agents()
    except Exception as e:  # noqa: BLE001 — fail closed
        log.warning(f"terminal: agents listing failed: {e!r}")
        return set()
    return {r.get("tmux_session") for r in rows if isinstance(r, dict) and r.get("tmux_session")}


def _terminal_upstream_url(query):
    """ws(s)://<API host>/ws/terminal with ONLY session, cols and rows: a token-shaped or any other
    client param never reaches the API's logs."""
    from urllib.parse import urlencode
    base = API_URL.rstrip("/")
    scheme, host = ("wss", base[len("https://"):]) if base.startswith("https://") else ("ws", base.split("://", 1)[-1])
    q = [(k, query[k]) for k in ("session", "cols", "rows") if query.get(k)]
    return f"{scheme}://{host}/ws/terminal" + (("?" + urlencode(q)) if q else "")


async def _record_terminal_event(request, session, event, code=None, reason=None):
    """One operator-actions ledger row per open and per close (away.record_terminal), off the loop.
    Best effort: a ledger that cannot be written never closes a terminal that is already open."""
    import asyncio
    device, surface = _answer_device(request), request.headers.get("X-Surface")
    person = _is_person_surface(request)

    def _write():
        import away as AW
        AW.record_terminal(ORCH_DIR, session, event, device=device, surface=surface, person=person,
                           code=code, reason=reason)
    try:
        await asyncio.get_event_loop().run_in_executor(None, _write)
    except Exception as e:  # noqa: BLE001 — bookkeeping, never a gate
        log.warning(f"operator-actions ledger write failed: {e!r}")


async def _ws_relay(dev_ws, up_ws, idle_s):
    """Shovel frames until one side ends, then close the other with that side's code + reason (the
    device vanished -> 1001 upstream; the API dropped abnormally -> 1011 to the device), or both with
    1000 "idle" after idle_s with no frame either way. Returns (who ended, code, reason)."""
    import aiohttp
    import asyncio
    loop = asyncio.get_running_loop()
    last = [loop.time()]
    ended = {}

    async def shovel(src, dst, name):
        reason, code = "", None
        while True:                      # not `async for`: it swallows the CLOSE frame and its reason
            msg = await src.receive()
            if msg.type == aiohttp.WSMsgType.TEXT:
                last[0] = loop.time()
                await dst.send_str(msg.data)
            elif msg.type == aiohttp.WSMsgType.BINARY:
                last[0] = loop.time()
                await dst.send_bytes(msg.data)
            elif msg.type == aiohttp.WSMsgType.CLOSE:
                code, reason = msg.data, msg.extra or ""     # from the frame: close_code lags it
                break
            elif msg.type in (aiohttp.WSMsgType.CLOSING, aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR):
                break
        ended.setdefault("by", (name, code if code is not None else src.close_code, reason))

    async def idle():
        while True:
            left = idle_s - (loop.time() - last[0])
            if left <= 0:
                ended.setdefault("by", ("idle", 1000, "idle"))
                return
            await asyncio.sleep(left)

    tasks = [asyncio.ensure_future(shovel(dev_ws, up_ws, "device")),
             asyncio.ensure_future(shovel(up_ws, dev_ws, "api")),
             asyncio.ensure_future(idle())]
    try:
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for t in tasks:
            t.cancel()
    by, code, reason = ended.get("by", ("device", None, ""))
    msg = (reason if isinstance(reason, bytes) else str(reason or "")).encode("utf-8", "replace") \
        if not isinstance(reason, bytes) else reason
    if by == "idle":
        for s in (dev_ws, up_ws):
            if not s.closed:
                await s.close(code=1000, message=b"idle")
    elif by == "device":
        if not up_ws.closed:
            await up_ws.close(code=code if code and code not in (1005, 1006) else 1001, message=msg)
    else:
        if not dev_ws.closed:
            await dev_ws.close(code=code if code and code not in (1005, 1006) else 1011, message=msg)
    return by, code, (reason.decode("utf-8", "replace") if isinstance(reason, bytes) else reason)


async def _terminal_close_all(code, reason):
    """Close every live terminal (shutdown): the device gets the code, and the relay then closes
    its upstream the usual way."""
    for dev_ws, _up in list(_TERMINAL_LIVE):
        if not dev_ws.closed:
            try:
                await dev_ws.close(code=code, message=str(reason).encode())
            except Exception:  # noqa: BLE001 — a socket already gone
                pass


async def _terminal_on_shutdown(app):
    await _terminal_close_all(1001, "shutdown")


async def handle_terminal_ws(request):
    """GET /terminal/ws?session=<tmux>&cols=<n>&rows=<n> -> WebSocket upgrade, relayed to the API's
    /ws/terminal. Every refusal is an HTTP status BEFORE the upgrade: 401 no principal, 403 fleet bearer /
    no inject / protected session, 404 Funnel / off-tailnet peer / unknown session, 400 bad session or
    not an upgrade, 409 this device already has this seat open, 429 cap, upstream refusal forwarded,
    502 API unreachable."""
    import aiohttp
    import asyncio
    from aiohttp import web
    from scripts.device_tokens import scopes_allow
    ran, principal = _resolved_principal(request)
    if not ran or not principal:                 # defence in depth; the middleware refused first
        return _json({"ok": False, "error": "unauthorized"}, status=401)
    dev = principal.get("id")
    if not dev or dev == "legacy":
        return _json({"ok": False, "error": "a paired device token is required here: the fleet bearer "
                                            "identifies no device to audit"}, status=403)
    if request.headers.get("Tailscale-Funnel-Request"):
        return _json({"ok": False, "error": "not found"}, status=404)
    if not _agent_file_peer_ok(_agent_file_peer(request)):
        return _json({"ok": False, "error": "not found"}, status=404)
    session = (request.query.get("session") or "").strip()
    if not TERMINAL_SESSION_RE.match(session):
        return _json({"ok": False, "error": "session required: letters, digits, _ and - (1-80)"}, status=400)
    if session not in await asyncio.get_event_loop().run_in_executor(None, _terminal_known_sessions):   # a fleet scan
        return _json({"ok": False, "error": "no such session"}, status=404)
    refusal = _protected_refusal(request, session)
    if refusal:
        return _json(refusal, status=403)
    # Validate the handshake BEFORE any upstream session: a malformed but authenticated request must
    # not open a PTY on the API that the prepare then refuses.
    if not web.WebSocketResponse().can_prepare(request).ok:
        return _json({"ok": False, "error": "not a valid WebSocket upgrade"}, status=400)
    key = (str(dev), session)
    if key in _TERMINAL_SESSIONS:
        return _json({"ok": False, "error": "a terminal is already open for this device and session"},
                     status=409)
    if len(_TERMINAL_SESSIONS) >= TERMINAL_MAX_SESSIONS:
        return _json({"ok": False, "error": "too many open terminals"}, status=429)
    _TERMINAL_SESSIONS[key] = 1                  # reserve before any await, so two upgrades cannot race
    who = _answer_device(request)
    try:
        client = aiohttp.ClientSession()
        try:
            try:
                # The API accepts this hop only with its reference-held relay credential.  This
                # is NOT client authentication: the paired-device token was checked above and is
                # never forwarded.
                from scripts import terminal_relay_secret
                up = await client.ws_connect(_terminal_upstream_url(request.query),
                                             headers={"X-Orchestra-Terminal-Relay": terminal_relay_secret.ensure()},
                                             max_msg_size=TERMINAL_MAX_MSG, autoping=True,
                                             timeout=aiohttp.ClientWSTimeout(ws_close=5))
            except aiohttp.WSServerHandshakeError as e:
                st = e.status if 400 <= (e.status or 0) <= 599 else 502
                return _json({"ok": False, "error": f"the API refused the terminal ({e.status})"}, status=st)
            except (aiohttp.ClientError, OSError, asyncio.TimeoutError) as e:
                log.warning(f"terminal: API unreachable: {e}")
                return _json({"ok": False, "error": "API unreachable"}, status=502)
            ws = web.WebSocketResponse(heartbeat=TERMINAL_HEARTBEAT_S, max_msg_size=TERMINAL_MAX_MSG)
            opened = False
            close_code, close_reason = None, None
            try:
                await ws.prepare(request)
                opened = True
                _TERMINAL_LIVE.add((ws, up))
                log.info(f"TERMINAL open {session} by {who}")
                await _record_terminal_event(request, session, "open")
                by, close_code, close_reason = await _ws_relay(ws, up, TERMINAL_IDLE_S)
                log.info(f"TERMINAL close {session} by {who}: {by} {close_code} {close_reason!r}")
            finally:
                _TERMINAL_LIVE.discard((ws, up))
                if not up.closed:
                    await up.close()
                # A disconnect may cancel the relay pump while aiohttp tears the request down.
                # Once an open was recorded, always write exactly one matching close row; it is
                # the audit proof for a shell that bypasses verified-inject.
                if opened:
                    await _record_terminal_event(request, session, "close",
                                                 code=close_code if close_code is not None else ws.close_code,
                                                 reason=close_reason)
            return ws
        finally:
            await client.close()
    finally:
        _TERMINAL_SESSIONS.pop(key, None)


def build_app():
    import asyncio
    from aiohttp import web
    # client_max_size MUST cover uploads — aiohttp's default is 1MB and would
    # silently 413 every photo (SPEC_ios-attach §B.1). Cap + small overhead.
    app = web.Application(client_max_size=UPLOAD_MAX_BYTES + 1024 * 1024,
                          middlewares=[gzip_middleware_factory(), scope_middleware_factory()])
    app[_events_stop_key()] = asyncio.Event()
    app.on_shutdown.append(_events_on_shutdown)
    app.on_shutdown.append(_attention_on_shutdown)
    app.on_shutdown.append(_terminal_on_shutdown)
    app.on_shutdown.append(_gptlive_on_shutdown)
    app.on_startup.append(_start_pending_model_switches)
    app.on_startup.append(_start_attention_detector)
    app.on_startup.append(_start_steer_watch)
    app.on_startup.append(_start_supervision)
    app.on_cleanup.append(_stop_pending_model_switches)
    app.on_cleanup.append(_stop_attention_detector)
    app.on_cleanup.append(_stop_steer_watch)
    app.router.add_get("/pending-approvals", handle_pending)
    app.router.add_post("/approval-answers", handle_answer)
    app.router.add_post("/secret-submit", handle_secret_submit)
    # One-button Connect. The episodes route first: /connect/episodes/... is never a provider.
    _install_connect_log_redaction()
    app.router.add_get("/connect/episodes/{id}", handle_connect_episode, allow_head=False)
    app.router.add_post("/connect/{provider}/start", handle_connect_start_post)
    app.router.add_get("/connect/{provider}/start", handle_connect_start_get, allow_head=False)
    app.router.add_get("/connect/{provider}/callback", handle_connect_callback, allow_head=False)
    app.router.add_get("/history", handle_history)
    app.router.add_get("/approvals/{id}", handle_approval_detail)
    app.router.add_get("/attention", handle_attention)
    app.router.add_post("/attention/seen", handle_attention_seen)
    app.router.add_get("/attention/rules", handle_attention_rules)
    app.router.add_post("/attention/rules", handle_attention_rules)
    app.router.add_put("/attention/rules/{id}", handle_attention_rules)
    app.router.add_delete("/attention/rules/{id}", handle_attention_rules)
    app.router.add_get("/supervision", handle_supervision)
    app.router.add_put("/supervision/default", handle_supervision_default)
    app.router.add_put("/supervision/agents/{agent}", handle_supervision_agent)
    app.router.add_put("/supervision/projects/{key}", handle_supervision_project)
    app.router.add_get("/supervision/roles", handle_supervision_roles)
    app.router.add_post("/supervision/roles", handle_supervision_roles)
    app.router.add_put("/supervision/roles/{id}", handle_supervision_roles)
    app.router.add_delete("/supervision/roles/{id}", handle_supervision_roles)
    app.router.add_post("/supervision/roles/{id}/duplicate", handle_supervision_roles)
    app.router.add_get("/grants", handle_grants)
    app.router.add_post("/grants", handle_grant_create)
    app.router.add_patch("/grants/{id}", handle_grant_patch)
    app.router.add_delete("/grants/{id}", handle_grant_delete)
    app.router.add_put("/gate/mode", handle_gate_mode)
    app.router.add_get("/gate/log", handle_gate_log)
    app.router.add_get("/gate/holds/{id}", handle_gate_hold)
    app.router.add_post("/approvals/{id}/discard", handle_approval_discard)
    app.router.add_post("/approvals/{id}/reopen", handle_approval_reopen)
    app.router.add_get("/auth/status", handle_auth_status, allow_head=False)
    app.router.add_post("/auth/start", handle_auth_start)
    app.router.add_post("/auth/code", handle_auth_code)
    app.router.add_get("/agents", handle_agents)
    app.router.add_get("/terminal/ws", handle_terminal_ws)
    app.router.add_get("/held", handle_held)
    app.router.add_get("/agent-thread", handle_agent_thread)
    app.router.add_get("/agent-thread/pairs", handle_agent_thread_pairs)
    app.router.add_post("/deliver-now", handle_deliver_now)
    app.router.add_post("/agent-wake", handle_agent_wake)
    app.router.add_get("/usage", handle_usage)
    app.router.add_get("/projects", handle_projects)
    app.router.add_get("/people", handle_people)
    app.router.add_get("/people/{person_id}", handle_person_detail)
    app.router.add_get("/pipeline", handle_pipeline)
    app.router.add_get("/briefing", handle_briefing)
    app.router.add_get("/away", handle_away)
    app.router.add_get("/away/tray", handle_away_tray)
    app.router.add_get("/away/look", handle_away_look)
    app.router.add_post("/away/look", handle_away_look)
    app.router.add_post("/away/tray/act", handle_away_tray_act)
    app.router.add_get("/away/tray/person/{person_id}", handle_away_tray_person)
    app.router.add_get("/away/tray/backlog", handle_away_tray_backlog)
    app.router.add_get("/brief/{person_key}", handle_brief)
    app.router.add_post("/brief/{person_key}/seen", handle_brief_seen)
    app.router.add_get("/voice-memory", handle_voice_memory)
    app.router.add_post("/agent-message", handle_agent_message)
    app.router.add_post("/agent-send-now", handle_agent_send_now)
    app.router.add_get("/agent-message-state", handle_agent_message_state)
    app.router.add_post("/agent-interrupt", handle_agent_interrupt)
    app.router.add_post("/agent-dev", handle_agent_dev)
    app.router.add_get("/agent-model", handle_agent_model)
    app.router.add_put("/agent-model", handle_agent_model)
    app.router.add_post("/presence", handle_presence)
    app.router.add_put("/push/token", handle_push_token_put)
    app.router.add_delete("/push/token", handle_push_token_delete)
    app.router.add_post("/push/send", handle_push_send)
    app.router.add_post("/agent-key", handle_agent_key)
    app.router.add_post("/agent-suggest", handle_agent_suggest)
    app.router.add_post("/agent-menu-capture", handle_agent_menu_capture)
    app.router.add_post("/menu-answer", handle_menu_answer)
    app.router.add_post("/menu-submit", handle_menu_submit)
    app.router.add_get("/agent-screen", handle_agent_screen)
    app.router.add_get("/agent-file", handle_agent_file)          # + HEAD (aiohttp allow_head)
    for _p in ("/register/open", "/register/cards", "/register/ingest", "/register/check", "/register/obligation/{id}",
               "/register/item/{id}"):
        app.router.add_get(_p, handle_register_get, allow_head=False)
    for _p in ("/register/commission", "/register/status", "/register/card", "/register/decide",
               "/register/obligation"):
        app.router.add_post(_p, handle_register_post)
    app.router.add_get("/transcripts/find", handle_transcripts, allow_head=False)
    app.router.add_get("/transcripts/pull", handle_transcripts, allow_head=False)
    app.router.add_get("/transcript", handle_transcript)
    app.router.add_get("/agent-tree", handle_agent_tree)
    app.router.add_get("/subagent-transcript", handle_subagent_transcript)
    app.router.add_post("/upload", handle_upload)
    app.router.add_get("/upload/{name}", handle_upload_get)   # + HEAD (aiohttp allow_head)
    app.router.add_post("/red-alert/report", handle_red_alert_report)
    app.router.add_get("/red-alert/reports", handle_red_alert_reports)
    app.router.add_get("/runtimes/available", handle_runtimes_available)
    app.router.add_post("/runtimes/available/refresh", handle_runtimes_available_refresh)
    app.router.add_get("/agents/new/parents", handle_agents_new_parents)
    app.router.add_post("/agents/new", handle_agents_new)
    app.router.add_post("/arturo/ptt", handle_arturo_ptt)
    app.router.add_post("/arturo/text", handle_arturo_text)
    app.router.add_post("/arturo/text/stream", handle_arturo_text_stream)
    app.router.add_post("/arturo/text/prewarm", handle_arturo_text_prewarm)
    app.router.add_post("/arturo/transcribe", handle_arturo_transcribe)
    app.router.add_get("/arturo/health", handle_arturo_health)
    app.router.add_get("/arturo/gptlive/ws", handle_arturo_gptlive_ws)
    app.router.add_get("/arturo/threads", handle_arturo_threads)
    app.router.add_get("/arturo/threads/{conversation_id}", handle_arturo_threads)
    app.router.add_patch("/arturo/threads/{conversation_id}", handle_arturo_thread_rename)
    app.router.add_delete("/arturo/threads/{conversation_id}", handle_arturo_thread_delete)
    app.router.add_post("/arturo/threads/{conversation_id}/jobs/{job_id}/cancel", handle_arturo_job_cancel)
    app.router.add_post("/arturo/threads/{conversation_id}/cards/{card_id}/dismiss", handle_arturo_card_dismiss)
    app.router.add_post("/arturo/ptt/stream/audio", handle_arturo_ptt_stream_audio)
    app.router.add_get("/arturo/ptt/stream/events", handle_arturo_ptt_stream_events)
    app.router.add_post("/arturo/ptt/stream/end", handle_arturo_ptt_stream_end)
    app.router.add_get("/arturo/ptt/vendor", handle_arturo_ptt_vendor)
    app.router.add_put("/arturo/ptt/vendor", handle_arturo_ptt_vendor)
    app.router.add_get("/arturo/ptt/voices", handle_arturo_ptt_voice)
    app.router.add_get("/arturo/ptt/voice", handle_arturo_ptt_voice)
    app.router.add_put("/arturo/ptt/voice", handle_arturo_ptt_voice)
    app.router.add_delete("/arturo/ptt/voice", handle_arturo_ptt_voice)
    app.router.add_get("/arturo/avatars", handle_arturo_avatar)
    app.router.add_get("/arturo/avatar", handle_arturo_avatar)
    app.router.add_put("/arturo/avatar", handle_arturo_avatar)
    app.router.add_delete("/arturo/avatar", handle_arturo_avatar)
    app.router.add_get("/arturo/assistant/name", handle_arturo_assistant_name)
    app.router.add_put("/arturo/assistant/name", handle_arturo_assistant_name)
    app.router.add_delete("/arturo/assistant/name", handle_arturo_assistant_name)
    app.router.add_get("/voice-call", handle_voice_call)
    app.router.add_get("/active-voice-call", handle_active_voice_call)
    app.router.add_get("/voice-calls", handle_voice_calls)
    app.router.add_post("/voice-call-ended", handle_voice_call_ended)
    app.router.add_get("/questionnaires", handle_questionnaires)
    app.router.add_get("/questionnaires/{id}", handle_questionnaire_detail)
    app.router.add_put("/questionnaires/{id}/draft", handle_questionnaire_draft)
    app.router.add_post("/questionnaires/{id}/submit", handle_questionnaire_submit)
    app.router.add_post("/questionnaires/{id}/discard", handle_questionnaire_discard)
    app.router.add_get("/events", handle_events)
    app.router.add_get("/health", handle_health)
    app.router.add_get("/gateway/identity", handle_gateway_identity)
    app.router.add_get("/gateway/capabilities", handle_gateway_capabilities)
    app.router.add_get("/menu-instance", handle_menu_instance)
    app.router.add_post("/pair/exchange", handle_pair_exchange)
    app.router.add_post("/device/upgrade", handle_device_upgrade)
    app.router.add_post("/device/revoked", handle_device_revoked)
    app.router.add_post("/surface", handle_surface_post)
    app.router.add_get("/live", handle_gemini_live)
    app.router.add_post("/telemetry", handle_telemetry)
    app.router.add_get("/telemetry", handle_telemetry_index)
    app.router.add_get("/telemetry/{id}", handle_telemetry_view)
    return app



# A telemetry attempt id is a file name, never a path (ARTURO-V3 P0.1, R18): it was pasted into
# state/telemetry/<id>_client.json on write and read, so ../ walked out of the directory.
_TELEMETRY_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]{0,127}$")


async def handle_telemetry(request):
    from aiohttp import web
    import hmac
    token = request.query.get("token") or ""
    expected = gateway_token()
    if not token or not expected or not hmac.compare_digest(token, expected):
        return web.Response(status=401, text="unauthorized")

    attempt_id = request.query.get("attempt_id")
    if not attempt_id:
        return web.Response(status=400, text="missing attempt_id")
    if not _TELEMETRY_ID_RE.fullmatch(attempt_id):
        return web.Response(status=400, text="bad attempt_id")

    try:
        data = await request.json()
    except Exception:
        return web.Response(status=400, text="invalid json")

    import json
    import os
    telemetry_dir = os.path.join(str(_data_dir()), "state", "telemetry")
    os.makedirs(telemetry_dir, exist_ok=True)
    out_path = os.path.join(telemetry_dir, f"{attempt_id}_client.json")
    with open(out_path, "w") as f:
        json.dump(data, f, indent=2)

    return web.Response(status=200, text="ok")

def get_telemetry_attempts():
    import os, glob, datetime
    tdir = os.path.join(str(_data_dir()), "state", "telemetry")
    os.makedirs(tdir, exist_ok=True)
    files = glob.glob(os.path.join(tdir, "*.json*"))
    attempt_times = {}
    for f in files:
        base = os.path.basename(f)
        if "_" in base:
            aid = base.split("_")[0]
            mtime = os.path.pathsep
            try:
                mtime = os.path.getmtime(f)
            except Exception:
                mtime = 0
            if aid not in attempt_times or mtime > attempt_times[aid]:
                attempt_times[aid] = mtime
    
    sorted_attempts = sorted(attempt_times.items(), key=lambda x: x[1], reverse=True)
    out = []
    for aid, mtime in sorted_attempts:
        dt = datetime.datetime.fromtimestamp(mtime).strftime('%Y-%m-%d %H:%M:%S')
        out.append((aid, dt))
    return out

def load_telemetry_events(attempt_id):
    import os, json
    tdir = os.path.join(str(_data_dir()), "state", "telemetry")
    events = []
    
    client_file = os.path.join(tdir, f"{attempt_id}_client.json")
    if os.path.exists(client_file):
        try:
            with open(client_file) as f:
                c_events = json.load(f)
                for e in c_events:
                    e["source"] = "client"
                    events.append(e)
        except Exception:
            pass

    server_file = os.path.join(tdir, f"{attempt_id}_server.jsonl")
    if os.path.exists(server_file):
        try:
            with open(server_file) as f:
                for line in f:
                    e = json.loads(line)
                    e["source"] = "server"
                    events.append(e)
        except Exception:
            pass
            
    events.sort(key=lambda x: x.get("timestamp", 0))
    return events

async def handle_telemetry_index(request):
    from aiohttp import web
    import asyncio
    loop = asyncio.get_running_loop()
    attempts = await loop.run_in_executor(None, get_telemetry_attempts)
    html = "<html><head><style>body{font-family:sans-serif;margin:40px;} li{margin-bottom:10px;}</style></head><body>"
    html += "<h1>Telemetry Dashboard</h1><ul>"
    for a, dt in attempts:
        html += f'<li><a href="/telemetry/{a}">{a}</a> <span style="color:#888;font-size:0.9em;margin-left:10px;">({dt})</span></li>'
    html += "</ul></body></html>"
    return web.Response(text=html, content_type="text/html")

async def handle_telemetry_view(request):
    from aiohttp import web
    import json
    import asyncio
    attempt_id = request.match_info["id"]
    if not _TELEMETRY_ID_RE.fullmatch(attempt_id):
        return web.Response(status=400, text="bad attempt id")
    loop = asyncio.get_running_loop()
    events = await loop.run_in_executor(None, load_telemetry_events, attempt_id)
    
    events_json = json.dumps(events, indent=2).replace("</", "<\\/")
    
    style = """
    body{font-family:sans-serif;margin:40px;} 
    table{border-collapse:collapse;width:100%;} 
    th,td{border:1px solid #ddd;padding:8px;text-align:left;} 
    .client{background-color:#e8f4f8;} 
    .server{background-color:#f8e8f8;}
    .header-container { display: flex; justify-content: space-between; align-items: center; }
    #copy-btn { padding: 8px 16px; cursor: pointer; background: #007bff; color: white; border: none; border-radius: 4px; font-size: 14px; }
    #copy-btn:hover { background: #0056b3; }
    #toast { visibility: hidden; min-width: 250px; background-color: #333; color: #fff; text-align: center; border-radius: 4px; padding: 16px; position: fixed; z-index: 1; right: 40px; top: 40px; font-size: 14px; transition: visibility 0s, opacity 0.5s linear; opacity: 0; }
    #toast.show { visibility: visible; opacity: 1; }
    """
    
    script = """
    <script>
    function copyLogs() {
        const data = document.getElementById("events-data").textContent;
        navigator.clipboard.writeText(data).then(function() {
            const toast = document.getElementById("toast");
            toast.className = "show";
            setTimeout(function(){ toast.className = toast.className.replace("show", ""); }, 2000);
        });
    }
    </script>
    """
    
    html = f"<html><head><style>{style}</style>{script}</head><body>"
    html += f"<script id='events-data' type='application/json'>{events_json}</script>"
    html += f"<div class='header-container'><h1>Attempt: {attempt_id}</h1><button id='copy-btn' onclick='copyLogs()'>Copy All Logs</button></div>"
    html += "<div id='toast'>Logs copied to clipboard!</div>"
    html += '<table><tr><th>Timestamp</th><th>Source</th><th>Event</th><th>Details</th></tr>'
    
    for e in events:
        ts = e.get("timestamp", 0)
        src = e.get("source", "")
        evt = e.get("event", "")
        dtl = json.dumps(e.get("details", {}))
        
        cls = "client" if src == "client" else "server"
        html += f'<tr class="{cls}"><td>{ts}</td><td>{src}</td><td>{evt}</td><td>{dtl}</td></tr>'
        
    html += "</table><br><a href='/telemetry'>Back</a></body></html>"
    return web.Response(text=html, content_type="text/html")


def make_token() -> str:
    """Generate + persist a gateway token (chmod 600). Idempotent-safe: prints
    the existing token if one is already present."""
    existing = gateway_token()
    if existing:
        print(existing); return existing
    TOKEN_FILE.parent.mkdir(parents=True, exist_ok=True)
    tok = secrets.token_urlsafe(32)
    TOKEN_FILE.write_text(tok)
    os.chmod(TOKEN_FILE, 0o600)
    print(tok)
    return tok


def _shutdown_deadline_s(raw, default=75.0):
    """Seconds a stop may take after SIGTERM. A bad value never stops the boot; 5 s floor, 300 s cap. The default is
    above aiohttp's own 60 s wait for in-flight handlers, so a slow but clean stop is never cut short (review #771)."""
    try:
        v = float(raw)
    except (TypeError, ValueError):
        return default
    if v != v:          # NaN
        return default
    return min(300.0, max(5.0, v))


#: A stop still running this long after the first SIGTERM dumps every thread's stack to stderr (the gateway log) and exits, so
#: the supervisor starts a fresh one (2026-12-01: the old gateway ignored TERM for 4 min, and no stack could be taken
#: from outside: ptrace is locked down). gm msg_cd388544.
SHUTDOWN_DEADLINE_S = _shutdown_deadline_s(os.environ.get("WATCH_GATEWAY_SHUTDOWN_DEADLINE_S", "75"))
_SHUTDOWN_DEADLINE_ARMED = []      # armed once: a second SIGTERM would otherwise restart the timer (review #771)


async def _install_shutdown_deadline(app):
    """Startup hook, wired by main() only (build_app serves the tests). aiohttp has already put SIGTERM on the loop
    (a wakeup-fd write the loop reads, plus a no-op Python handler); this handler arms the deadline at once, from the
    main thread, even while the loop itself is stuck, and then calls the handler it replaced."""
    import signal
    prev = signal.getsignal(signal.SIGTERM)

    def _on_term(signum, frame):
        import faulthandler
        if not _SHUTDOWN_DEADLINE_ARMED:
            _SHUTDOWN_DEADLINE_ARMED.append(True)
            faulthandler.dump_traceback_later(SHUTDOWN_DEADLINE_S, exit=True)
        if callable(prev):
            prev(signum, frame)
    signal.signal(signal.SIGTERM, _on_term)


# ---------------------------------------------------------------------------
# Loop-stall watchdog (gm msg_8f3f079a: an 8.8 s freeze in an Arturo call, 2026-12-15, with no request in the
# gap to blame). A heartbeat on the loop stamps the time every LOOP_BEAT_S; a daemon thread checks it, and when the
# loop has not beaten for LOOP_STALL_S it logs the LOOP THREAD's stack (sys._current_frames: file, line, function
# and the source line; never a local variable), so the next freeze names the call that held the loop. Again every
# LOOP_STALL_REDUMP_S while it lasts (at most LOOP_STALL_MAX_DUMPS), then one line when it ends. Logging only.
# ---------------------------------------------------------------------------

def _loop_stall_s(raw, default=2.0):
    """Seconds without a beat that count as a stall. 0 (or less) = off; a bad value = the default; 0.5 s floor."""
    try:
        v = float(raw)
    except (TypeError, ValueError):
        return default
    if v != v:          # NaN
        return default
    if v <= 0:
        return 0.0
    return min(60.0, max(0.5, v))


LOOP_STALL_S = _loop_stall_s(os.environ.get("WATCH_GATEWAY_LOOP_STALL_S", "2"))
LOOP_BEAT_S = 0.25
LOOP_STALL_REDUMP_S = 5.0
LOOP_STALL_MAX_DUMPS = 3
LOOP_STACK_FRAMES = 25


def _thread_stack(thread_id, limit=LOOP_STACK_FRAMES):
    """One line naming where a thread is: innermost frame first, "file:line func `source`" joined by " < "."""
    import traceback
    frame = sys._current_frames().get(thread_id)
    if frame is None:
        return "(thread gone)"
    frames = traceback.extract_stack(frame)[-limit:]
    parts = []
    for f in reversed(frames):
        src = (f.line or "").strip()
        parts.append(f"{os.path.basename(f.filename)}:{f.lineno} {f.name}" + (f" `{src[:120]}`" if src else ""))
    return " < ".join(parts)


def _other_threads(skip, limit=20, frames=3):
    """Where every OTHER thread is (name: its innermost frames), for the first dump of a stall: a loop waiting on a
    lock or on the GIL shows only acquire(), and the holder is in another thread."""
    import threading
    names = {t.ident: t.name for t in threading.enumerate()}
    out = []
    for tid in sorted(sys._current_frames()):
        if tid in skip:
            continue
        if len(out) == limit:
            out.append("...")
            break
        out.append(f"[{names.get(tid, tid)}] {_thread_stack(tid, frames)}")
    return " | ".join(out)


class LoopWatchdog:
    """beat() runs on the loop; check() runs on the watchdog thread. Pure apart from the clock and the stack read,
    so a test drives it with a fake clock."""

    def __init__(self, loop_thread_id, stall_s, clock=None, logger=None):
        import time as _t
        self.tid = loop_thread_id
        self.stall_s = stall_s
        self.clock = clock or _t.monotonic
        self.log = logger or log
        self.last = self.clock()
        self.stalled_from = None        # the last beat before the stall
        self.dumps = 0
        self.next_dump = 0.0

    def beat(self):
        self.last = self.clock()

    def check(self):
        now, last = self.clock(), self.last
        if now - last >= self.stall_s:
            if self.stalled_from != last:           # a new stall
                self.stalled_from, self.dumps, self.next_dump = last, 0, now
            if self.dumps < LOOP_STALL_MAX_DUMPS and now >= self.next_dump:
                self.dumps += 1
                self.next_dump = now + LOOP_STALL_REDUMP_S
                self.log.warning(f"loop-stall: no beat for {now - last:.1f} s (dump {self.dumps}); loop thread at "
                                 f"{_thread_stack(self.tid)}")
                if self.dumps == 1:
                    import threading
                    self.log.warning(f"loop-stall: other threads: {_other_threads({self.tid, threading.get_ident()})}")
        elif self.stalled_from is not None:
            self.log.warning(f"loop-stall: ended, the loop was held {last - self.stalled_from:.1f} s")
            self.stalled_from = None


async def _install_loop_watchdog(app):
    """Startup hook, wired by main() only (build_app serves the tests). Off when WATCH_GATEWAY_LOOP_STALL_S <= 0."""
    import asyncio
    import threading
    if LOOP_STALL_S <= 0:
        return
    wd = LoopWatchdog(threading.get_ident(), LOOP_STALL_S)
    stop = threading.Event()

    async def heartbeat():
        while True:
            wd.beat()
            await asyncio.sleep(LOOP_BEAT_S)

    def watch():
        while not stop.wait(LOOP_BEAT_S):
            try:
                wd.check()
            except Exception as e:  # noqa: BLE001 — a diagnosis aid never takes anything down
                log.warning(f"loop-stall: check failed: {type(e).__name__}")

    task = asyncio.ensure_future(heartbeat())
    threading.Thread(target=watch, name="loop-stall-watchdog", daemon=True).start()

    async def _stop(_app):
        stop.set()
        task.cancel()
    app.on_cleanup.append(_stop)
    log.info(f"loop-stall: watchdog on (stall {LOOP_STALL_S:g} s)")


def main():
    if "--make-token" in sys.argv:
        make_token(); return
    if not gateway_token():
        print("[watch_gateway] refusing to start: no token "
              "(run: python3 watch_gateway.py --make-token)", file=sys.stderr)
        sys.exit(2)
    from aiohttp import web
    try:
        from scripts import arturo_stamp
        arturo_stamp.ensure(_data_dir())      # Arturo's principal stamp secret, made on first start
    except Exception as e:  # noqa: BLE001 — without it Arturo simply never sees a fleet turn
        print(f"[watch_gateway] arturo stamp secret not created: {e}", file=sys.stderr)
    try:
        done = reconcile_inject_journal()
        if done:
            print(f"[watch_gateway] inject-journal reconcile: {done}", file=sys.stderr)
    except Exception as e:  # noqa: BLE001 — reconcile only: never keep the gateway down for it
        print(f"[watch_gateway] inject-journal reconcile failed: {e!r}", file=sys.stderr)
    app = build_app()
    app.on_startup.append(_install_shutdown_deadline)
    app.on_startup.append(_install_loop_watchdog)
    print(f"[watch_gateway] listening on http://{GATEWAY_HOST}:{GATEWAY_PORT}", file=sys.stderr)
    web.run_app(app, host=GATEWAY_HOST, port=GATEWAY_PORT, print=None)


if __name__ == "__main__":
    main()
