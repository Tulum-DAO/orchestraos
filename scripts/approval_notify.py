"""Turn a pending approval row into a push: the gateway's APNs sender when `[push] delivery = "direct"` and a device
is registered (apns_sender.py, POST /push/send), else a self-hosted ntfy push with 3 id-bound action buttons.
Primary trigger: called inline by approval.py request (instant). Backstop: cron re-notify."""
import json, os, sys, urllib.error, urllib.request
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from approval_config import (NTFY_BASE, NTFY_APPROVALS_TOPIC, NTFY_ANSWERS_TOPIC,
                             ntfy_token, ESCALATE_REPEAT_MINUTES,
                             PHONE_TAILNET_HOST, PHONE_OFFTAILNET_THRESHOLD_S,
                             TAILSCALE_STATUS_TIMEOUT_S, ESCALATION_DIGEST_MAX_SINGLES)
from approval_schema import ApprovalStore
from questionnaire_schema import QuestionnaireStore
import notify_policy


#: More cards than this held by quiet hours go out as ONE summary push when they end, not one push each.
QUIET_SUMMARY_OVER = 3
SUPPRESSED_PREFIX = "suppressed:"
HELD_PREFIX = "held:quiet"


def _stamp_skip(store, table, rid, value, *, over_held=False):
    """Write notify_skipped (the audit stamp; stamp_outrun_skips' 'answered-before-push' never overwrites it). A
    suppression may replace a quiet-hours hold; nothing replaces a suppression. Best effort: a DB without the
    column (not migrated yet) only loses the stamp."""
    import sqlite3
    cond = ("(notify_skipped IS NULL OR notify_skipped LIKE 'held:quiet%')" if over_held else "notify_skipped IS NULL")
    c = store._conn()
    try:
        c.execute(f"UPDATE {table} SET notify_skipped=? WHERE id=? AND {cond}", [value, rid])
        c.commit()
    except sqlite3.OperationalError as e:
        print(f"[approval_notify] could not stamp {rid} {value}: {e}", file=sys.stderr)
    finally:
        c.close()


def _policy_gate(kind, row, store):
    """Settings › Notifications (notify_policy.py): may this card be pushed now? A card is always something waiting on
    the person ("needs_me"). Returns the decision and stamps the row:
      ok          push it
      suppressed  notify_skipped = 'suppressed:<level>@<ts>': handled, never pushed later (the backstop skips it),
                  so switching back to All does not flood old cards
      quiet       notify_skipped = 'held:quiet@<ts>', notified_at left empty: the backstop pushes it once quiet
                  hours end (one summary push when more than QUIET_SUMMARY_OVER waited)
    Telegram is install-wide and does not ask (Settings says so when it is on)."""
    from datetime import datetime, timezone
    agent = (row or {}).get("from_agent")
    d = notify_policy.decision("needs_me", agent)
    if d == notify_policy.OK:
        return d
    table = "approval_requests" if kind == "approval" else "questionnaires"
    ts = datetime.now(timezone.utc).isoformat()
    if d == notify_policy.SUPPRESSED:
        _stamp_skip(store, table, row["id"], f"{SUPPRESSED_PREFIX}{notify_policy.current_level(agent)}@{ts}", over_held=True)
    else:
        _stamp_skip(store, table, row["id"], f"{HELD_PREFIX}@{ts}")
    return d


def _suppressed(row):
    return str((row or {}).get("notify_skipped") or "").startswith(SUPPRESSED_PREFIX)


def _held(row):
    return str((row or {}).get("notify_skipped") or "").startswith(HELD_PREFIX)

def _http_post(url, headers, data):
    req = urllib.request.Request(url, data=data.encode() if isinstance(data, str) else data,
                                 headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=10) as r:
        return r.status

def push_text(row):
    """A card's question as a push or a text message shows it: no card chrome around it, so a secure form
    (kind secret_form, whose card draws "Secure form" from its kind) says what it is. apns_sender.card_from_approval
    builds the same text for the direct banner."""
    q = str(row.get("question") or "")
    return f"Secure form: {q}" if row.get("kind") == "secret_form" else q


# A secure form is answered ONLY in its dashboard form: a text never offers an option to reply with, so the secret
# is never typed into a chat.
SECRET_FORM_ANSWER = ("Answer it only in the secure form on the OrchestraOS dashboard. "
                      "Never send the secret in a message.")


def build_payload(row, token):
    """Build the JSON publish payload for ntfy's root endpoint.
    Action bodies are JSON strings embedded inside the JSON document — comma-safe,
    unlike the X-Actions header form which splits on commas and truncates JSON bodies."""
    answers_url = f"{NTFY_BASE}/{NTFY_ANSWERS_TOPIC}"
    base = {
        "topic": NTFY_APPROVALS_TOPIC,
        "title": f"Approval {row['id']} — {row['from_agent']}",
        "message": row["question"],
        "priority": 4,
    }
    # kind=menu: NO quick-action buttons (orchestra-builder ruling msg_0318716b,
    # mirrors the watch rule at ApprovalPoller.swift:223). The options ARE the
    # actions and answer only through the §1a option contract; a label posted
    # as a legacy {id, answer} is rejected by the gateway (400) and would be
    # recorded as a mis-answer by approval_listener. Tap opens the app.
    if row.get("kind") == "menu":
        return base
    # kind=secret_form (the secure form): the push says so (push_text). NO action buttons: only the form can answer
    # it (apply_answer refuses every verb on this kind).
    if row.get("kind") == "secret_form":
        return {**base, "message": push_text(row)}
    opts = json.loads(row["options"])
    labels = {"approve": "Approve", "deny": "Deny", "hold": "Hold"}
    actions = []
    for opt in opts[:3]:  # ntfy caps at 3 action buttons
        actions.append({
            "action": "http",
            "label": labels.get(opt, opt),
            "url": answers_url,
            "method": "POST",
            "headers": {"Authorization": f"Bearer {token}"},
            "body": json.dumps({"id": row["id"], "answer": opt}),  # JSON string, comma-safe in JSON publish form
            "clear": True,
        })
    return {**base, "actions": actions}

# --- Outward-action ledger (docs/OUTWARD_ACTIONS.md, notify policy) ---------------------------------
# The first ntfy push and the first Telegram ping are outward actions with no card of their own:
# each is claimed (claim_direct) before the network call and finished after it, so a notifier
# killed between claim and send leaves an `uncertain` row instead of a silent duplicate. A
# dropped push contradicts the delivery contract (held, never dropped) while a duplicate push is
# the lesser harm, so notify.* rows carry policy='at_least_once': an uncertain push gets ONE
# more attempt (attempt=2, the cron backstop is the driver), never a third. An exception BEFORE
# the network call is not_run ("<Class>: before send", retried as before); DURING/AFTER it is
# uncertain ("<Class>: during send"). approval_resume.escalate and refire_on_return are NOT wrapped
# (their repeats are designed).
def _ledger():
    import outward_ledger
    return outward_ledger


def _ledger_claim(action, key):
    """A ledger claim for one send, or None when the ledger refuses it (already running, or the
    one allowed resend is spent): then nothing is sent and the caller logs one line."""
    return _ledger_claim_state(action, key)[0]


def _ledger_claim_state(action, key):
    """(claim, None) when the send may go, else (None, the refusing row's state)."""
    L = _ledger()
    try:
        return L.claim_direct(action, {"card_id": key}, actor="approval_notify", policy="at_least_once"), None
    except L.LedgerRefused as e:
        print(f"[approval_notify] {action} for {key} not sent: {e.reason} (state: {e.state})", file=sys.stderr)
        return None, e.state


def _ledger_finish(claim, state, reason):
    try:
        _ledger().finish(claim["action_hash"], state, reason)
    except Exception as e:  # noqa: BLE001 — the send already happened or not; the ledger line is secondary
        print(f"[approval_notify] ledger finish {claim['action_hash'][:12]} {state} failed: {e}", file=sys.stderr)


def _gateway():
    """(gateway url, bearer) as every caller outside the gateway finds them (gateway_deliver.py)."""
    import gateway_deliver
    return gateway_deliver.gateway_url(), gateway_deliver.gateway_token()


STOP = "stop"   # _direct_push: another notifier owns this card's push; send nothing, stamp nothing


def _direct_push(field, rid, body=None):
    """With `[push] delivery = "direct"`, ask the gateway's APNs sender (POST /push/send) to push this card. True when
    it sent a push, or the burst summary that stands for it: the card is notified and ntfy is not used. False (not
    direct, no device registered, nothing reached a device, the gateway unreachable or refusing) leaves today's ntfy
    path to run. Claimed in
    the outward ledger as notify.apns, like the ntfy push."""
    try:
        import apns_sender
        if apns_sender.load_config().delivery != "direct":
            return False
    except Exception:  # noqa: BLE001 — an unreadable config is "not direct"
        return False
    claim, state = _ledger_claim_state("notify.apns", rid)
    if claim is None and state == "executing":
        # The holder may be dead (a notifier killed mid-send, e.g. by a gateway restart): the ledger's sweep marks a
        # lost claim uncertain, which allows its one resend. Without this a dead holder's card got no push at all
        # until some approval.py verb happened to sweep.
        try:
            _ledger().sweep()
        except Exception as e:  # noqa: BLE001 — a sweep fault leaves the claim as it was
            print(f"[approval_notify] ledger sweep failed: {type(e).__name__}", file=sys.stderr)
        claim, state = _ledger_claim_state("notify.apns", rid)
    if claim is None:
        # Another notifier holds this card's push right now (executing): it stamps the card, or falls back to ntfy
        # itself if nothing reached a device. Sending ntfy here too would buzz the card twice (codex
        # BLOCK at 1e6942d3). Any other refusal (the one resend after an uncertain try is spent) keeps the ntfy
        # backup: a card is never left with no push at all.
        return STOP if state in ("executing", "approved", "asked") else False
    stage = "before"
    try:
        url, bearer = _gateway()
        req = urllib.request.Request(f"{url}/push/send", data=json.dumps(body or {field: rid}).encode(), method="POST",
                                     headers={"Authorization": f"Bearer {bearer}", "Content-Type": "application/json"})
        stage = "during"
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                got = json.loads(r.read() or b"{}")
        except urllib.error.HTTPError as e:        # the gateway answered: it refused, nothing went out
            try:
                got = json.loads(e.read() or b"{}")
            except ValueError:                     # a non-JSON refusal (an aiohttp 500) is still "nothing went out"
                got = {"ok": False, "reason": f"http_{e.code}"}
    except Exception as e:  # noqa: BLE001 — an APNs fault must never cost the card its ntfy push
        _ledger_finish(claim, "not_run" if stage == "before" else "uncertain", f"{type(e).__name__}: {stage} send")
        print(f"[approval_notify] direct push for {rid} not sent: {type(e).__name__}", file=sys.stderr)
        return False
    # Sent means a device got a push: the card's own, or the burst summary standing for it (the gateway marks a
    # summary `coalesced` only when it reached a device). A summary that failed is not the card's push.
    sent = bool(isinstance(got, dict) and got.get("ok") and got.get("sent", 0) >= 1)
    reason = "sent" if sent else str((got or {}).get("reason") or (got or {}).get("error") or "not sent")
    _ledger_finish(claim, "done" if sent else "not_run", reason)
    return sent


def notify(rid, store=None):
    store = store or ApprovalStore()
    row = store.get(rid)
    if not row or row["status"] != "pending":
        return
    if _policy_gate("approval", row, store) != notify_policy.OK:
        return
    pushed = _direct_push("card_id", rid)
    if pushed == STOP:
        return
    if pushed:
        store.set_notified(rid)
        return
    claim = _ledger_claim("notify.ntfy", rid)
    if claim is None:
        return
    stage = "before"
    try:
        token = ntfy_token()
        if not token:                                   # never silently push without auth
            raise RuntimeError("ntfy token missing (~/.config/jarvis/ntfy-token) — refusing to push unauthenticated")
        payload = build_payload(row, token)
        headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
        stage = "during"
        _http_post(NTFY_BASE, headers, json.dumps(payload))   # POST to ROOT, topic is in the body
    except Exception as e:
        _ledger_finish(claim, "not_run" if stage == "before" else "uncertain",
                       f"{type(e).__name__}: {stage} send")
        raise
    _ledger_finish(claim, "done", "sent")
    store.set_notified(rid)

def repush_notify(rid, seq, store=None):
    """The push for one `approval.py repush` (gm msg_ac992165): at most once per (card, seq), so a caller retrying
    the same reminder never buzzes twice. The push itself is the normal notify() path (policy gate, direct APNs
    with the card id as collapse id, ntfy fallback). Returns:
      sent         notify() stamped the card notified
      already      this reminder is already out: a done row for (card, seq), or the card is stamped notified (repush
                   clears notified_at, so a stamp means the new title went out: by an earlier try, the backstop
                   after quiet hours, or another notifier)
      not_pending  the card was answered or closed since: nothing to push
      held         another repush of this (card, seq) is running now
      uncertain    an earlier try of this (card, seq) died mid-send: it may have gone; this seq is never resent (the
                   backstop owns the card's one allowed resend)
      not_sent     nothing went out (policy held it, no device, ntfy failed): retry the same seq, or let the
                   backstop deliver a held push
    A done row does not block a new ledger claim, so 'already' is checked first; the claim covers two retries
    racing each other."""
    store = store or ApprovalStore()
    L = _ledger()
    args = {"card_id": rid, "seq": int(seq)}
    h = L.canonical_hash("notify.repush", args)
    if any(r.get("state") == "done" for r in L.show(action_hash=h)):
        return "already"
    row = store.get(rid) or {}
    if row.get("status") != "pending":
        return "not_pending"
    if row.get("notified_at"):
        return "already"
    try:
        claim = L.claim_direct("notify.repush", args, actor="approval_notify", policy="once")
    except L.LedgerRefused as e:
        print(f"[approval_notify] repush {rid} #{seq} not sent: {e.reason} (state: {e.state})", file=sys.stderr)
        if e.state == "done":
            return "already"
        return "uncertain" if e.state == "uncertain" else "held"
    try:
        notify(rid, store=store)
    except Exception as e:  # noqa: BLE001 — notify's own claims settled that push; this seq stays retryable
        _ledger_finish(claim, "not_run", f"notify raised {type(e).__name__}")
        print(f"[approval_notify] repush {rid} #{seq} not sent: {type(e).__name__}: {e}", file=sys.stderr)
        return "not_sent"
    row = store.get(rid) or {}
    if row.get("notified_at"):
        _ledger_finish(claim, "done", "sent")
        return "sent"
    _ledger_finish(claim, "not_run", "notify sent nothing (policy, no device or not pending)")
    return "not_sent"


def build_qnr_payload(row):
    """Questionnaire push (spec §5): title + 'N questions', NO per-question
    actions — the container answers via the app's paged flow, so the default
    tap (open the app) is the only affordance."""
    return {
        "topic": NTFY_APPROVALS_TOPIC,
        "title": f"Questionnaire — {row['from_agent']}",
        "message": f"{row['title']} ({row['question_count']} questions)",
        "priority": 4,
    }

def notify_questionnaire(qid, store=None):
    store = store or QuestionnaireStore()
    row = store.get(qid)
    if not row or row["status"] != "pending":
        return
    if _policy_gate("qnr", row, store) != notify_policy.OK:
        return
    pushed = _direct_push("qnr_id", qid)
    if pushed == STOP:
        return
    if pushed:
        store.set_notified(qid)
        return
    token = ntfy_token()
    if not token:                                   # never silently push without auth
        raise RuntimeError("ntfy token missing (~/.config/jarvis/ntfy-token) — refusing to push unauthenticated")
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    _http_post(NTFY_BASE, headers, json.dumps(build_qnr_payload(row)))
    store.set_notified(qid)

# ---------------------------------------------------------------------------
# S3 item 2 — Telegram notify channel (Universal Decision-Surface Pipeline
# spec §2.4). the operator: "sends me a telegram (for now)." Every newly-surfaced row
# fires a Telegram ping ALONGSIDE the ntfy app push. PER-CHANNEL dedup (build
# guard §3.1-c): a failed channel retries WITHOUT re-sending the succeeded one.
# ntfy's success is the row's notified_at (unchanged); Telegram's success lives
# in this independent sidecar, so neither channel re-spams on the other's
# failure. One Telegram per row (approval id / qnr id), pruned when the row
# leaves pending. Uses tg-notify.sh — NEVER raw curl.
# ---------------------------------------------------------------------------
TG_NOTIFY_STATE = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "..", "state", "notify-telegram-state.json")


def _load_tg_state(path):
    try:
        with open(path) as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (FileNotFoundError, ValueError, OSError):
        return {}


def _save_tg_state(path, state):
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    tmp = f"{path}.tmp"
    with open(tmp, "w") as f:
        json.dump(state, f)
    os.replace(tmp, path)   # atomic — never a torn read on a concurrent beat


def _tg_send(text):
    """One Telegram ping via the operator's verified tg-notify.sh (NEVER raw curl).
    True only on ok exit(0). Never raises — caller decides retry.
    Refused under pytest: the script carries live credentials, so a test that
    reaches here would send a real message. A test injects send=."""
    import subprocess
    import approval_config
    if approval_config.under_pytest():
        print("[approval_notify] _tg_send refused under pytest (inject send=)", file=sys.stderr)
        return False
    here = os.path.dirname(os.path.abspath(__file__))
    r = subprocess.run(["bash", os.path.join(here, "tg-notify.sh"), text],
                       capture_output=True, text=True, timeout=15)
    return r.returncode == 0


def _tg_text_for_approval(row):
    return (f"APPROVAL — {row['from_agent']}: {push_text(row)} "
            f"— open OrchestraOS to answer.")


def _tg_text_for_qnr(row):
    return (f"QUESTIONNAIRE — {row['from_agent']}: {row['title']} "
            f"({row['question_count']} questions) — open OrchestraOS.")


def notify_telegram(key, text, state=None, state_path=None, send=None):
    """Send EXACTLY ONE Telegram ping per key, sidecar-deduped. No-op if already
    sent. Returns True if sent-or-already-sent, False if the send failed (state
    NOT stamped → retried next beat). When `state` is passed in, mutates it in
    place and does NOT persist (caller batches the save); else loads+saves the
    sidecar itself. send/state injectable for tests."""
    state_path = state_path or TG_NOTIFY_STATE
    send = send or _tg_send
    owns_state = state is None
    state = _load_tg_state(state_path) if owns_state else state
    if state.get(key, {}).get("sent_at"):
        return True                                   # per-channel dedup
    claim = _ledger_claim("notify.telegram", key)
    if claim is None:
        return False                                  # not stamped; the ledger said why
    ok = False
    try:
        ok = bool(send(text))
    except Exception as e:  # noqa: BLE001 — a failed channel is retriable, never fatal
        print(f"[approval_notify] telegram {key} failed: {e}", file=sys.stderr)
        _ledger_finish(claim, "uncertain", f"{type(e).__name__}: during send")
    else:
        _ledger_finish(claim, "done" if ok else "not_run", "sent" if ok else "send failed")
    if ok:
        import time as _t
        state[key] = {"sent_at": _t.time()}
    if owns_state:
        _save_tg_state(state_path, state)
    return ok


# ---------------------------------------------------------------------------
# Off-tailnet escalation (gm commission msg_c5757395 — fix (a) of the
# apr_321ad47b delivery gap). ntfy (:9080) is served tailnet-only: when the operator's
# phone is OFF Tailscale the push publishes fine and dies silently. Three parts:
#   (1) phone_tailnet_status — `tailscale status --json` peer for the phone;
#       off-tailnet = Online false AND last-seen older than the threshold.
#       Timeout / parse error / peer missing => FAIL-OPEN as ON (never spam).
#   (2) escalate_offtailnet — while off, EVERY pending card gets a FULL Telegram
#       card (question + options + reply instructions), sidecar-deduped under
#       an `escalate:` key, stamped only on a verified ok send (S3 discipline).
#   (3) refire_on_return — the off->on transition re-fires the ntfy push for
#       still-pending cards that were pushed BEFORE the return, once per return.
# Every decision is logged (the operator standing rule: never silent).
# ---------------------------------------------------------------------------
TAILNET_NOTIFY_STATE = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "..", "state", "notify-tailnet-state.json")
_ESCALATION_LOG_DEFAULT = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "..", "logs", "notify-escalation.log")


def _tailnet_state_path():
    """TAILNET_NOTIFY_STATE_PATH overrides the prod sidecar (tests -> tmp via
    conftest); resolved at CALL time so a cron_backstop() call without the
    kwarg can never write state/ from a test run (gm msg_083b5273 (2))."""
    return os.environ.get("TAILNET_NOTIFY_STATE_PATH") or TAILNET_NOTIFY_STATE


def _escalation_log_path():
    """NOTIFY_ESCALATION_LOG_PATH overrides the prod log (tests -> tmp via conftest)."""
    return os.environ.get("NOTIFY_ESCALATION_LOG_PATH") or _ESCALATION_LOG_DEFAULT


def _escalation_log(msg):
    """Durable + stdout (the cron log). Best-effort; never raises in the beat."""
    import time as _t
    line = f"{_t.strftime('%Y-%m-%dT%H:%M:%S%z')} [notify-escalation] {msg}"
    print(line)
    try:
        path = _escalation_log_path()
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        with open(path, "a") as f:
            f.write(line + "\n")
    except OSError:
        pass


def _parse_iso_epoch(v):
    """ISO-8601 (Z or offset) or epoch -> float epoch; None when unparsable."""
    from datetime import datetime, timezone
    if v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v)
    try:
        sv = str(v).strip()
        if sv.endswith("Z"):
            sv = sv[:-1] + "+00:00"
        # tailscale emits fractional seconds of arbitrary width; fromisoformat
        # (3.11+) accepts them. Zero-date = "never seen" -> None.
        d = datetime.fromisoformat(sv)
        if d.year <= 1:
            return None
        if d.tzinfo is None:
            d = d.replace(tzinfo=timezone.utc)
        return d.timestamp()
    except (ValueError, TypeError):
        return None


def _run_tailscale_status(cmd, timeout):
    import subprocess
    if os.environ.get("APPROVAL_NOTIFY_NO_TAILSCALE") == "1":     # test runs (scripts/conftest.py)
        raise FileNotFoundError("tailscale disabled by APPROVAL_NOTIFY_NO_TAILSCALE")
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)


def phone_tailnet_status(now=None, run=None, host=None, threshold_s=None, timeout_s=None):
    """{"online", "off_tailnet", "last_seen", "reason"} for the operator's phone.
    off_tailnet is True ONLY on positive evidence (peer found, Online false,
    last-seen older than threshold). Anything unknown fails OPEN (off=False,
    reason 'unknown:<why>') and is logged — an unknown must never spam."""
    import time as _t
    now = _t.time() if now is None else now
    host = host or PHONE_TAILNET_HOST
    threshold_s = PHONE_OFFTAILNET_THRESHOLD_S if threshold_s is None else threshold_s
    timeout_s = TAILSCALE_STATUS_TIMEOUT_S if timeout_s is None else timeout_s
    run = run or _run_tailscale_status
    out = {"online": True, "off_tailnet": False, "last_seen": None, "reason": "unknown"}
    try:
        r = run(["tailscale", "status", "--json"], timeout=timeout_s)
        doc = json.loads(r.stdout)
        peer = None
        for p in (doc.get("Peer") or {}).values():
            dns = (p.get("DNSName") or "").lower()
            if dns.startswith(host.lower() + ".") or (p.get("HostName") or "").lower() == host.lower():
                peer = p
                break
        if peer is None:
            out["reason"] = f"unknown:peer_missing:{host}"
        elif peer.get("Online"):
            out.update(online=True, off_tailnet=False, reason="online")
        else:
            seen = _parse_iso_epoch(peer.get("LastSeen"))
            out["online"] = False
            out["last_seen"] = seen
            if seen is None:
                out["reason"] = "unknown:no_last_seen"
            elif (now - seen) > threshold_s:
                out.update(off_tailnet=True, reason=f"offline_for:{int(now - seen)}")
            else:
                out["reason"] = f"offline_recent:{int(now - seen)}"
    except Exception as e:  # noqa: BLE001 — timeout / no binary / bad json: fail OPEN
        out["reason"] = f"unknown:{type(e).__name__}"
    if out["reason"].startswith("unknown:"):
        _escalation_log(f"tailnet status {out['reason']} -> fail-open ON-tailnet (no escalation)")
    return out


def _tg_full_card_text(row):
    """The FULL card for Telegram: what the app would show, plus how to answer
    without the app. Not the ~159-char stub the operator missed on apr_321ad47b."""
    head = [
        f"ESCALATION — your phone has been off Tailscale, so the OrchestraOS push could not reach you.",
        f"Card {row['id']} from {row['from_agent']}:",
        "",
        push_text(row),
        "",
    ]
    if row.get("kind") == "secret_form":
        return "\n".join(head + ["To answer: reconnect Tailscale. " + SECRET_FORM_ANSWER])
    labels = _card_option_labels(row)
    lines = [
        *head,
        "Options:",
        *labels,
        "",
        "To answer: reconnect Tailscale and open OrchestraOS (the card is still pending), "
        f"or reply to this message with '{row['id']}: <option>' and the GM will relay it.",
    ]
    return "\n".join(lines)


def _tg_full_card_text_qnr(q):
    return ("ESCALATION — your phone has been off Tailscale, so the OrchestraOS push could not reach you.\n"
            f"Questionnaire {q['id']} from {q['from_agent']}: {q['title']} "
            f"({q['question_count']} questions).\n\n"
            "To answer: reconnect Tailscale and open OrchestraOS (it is still pending).")


def _card_option_labels(row):
    labels = []
    menu = row.get("menu")
    try:
        m = json.loads(menu) if isinstance(menu, str) else (menu or {})
        for i, o in enumerate(m.get("options") or [], 1):
            n = o.get("n") or str(i)
            labels.append(f"{n}. {o.get('label', '')}".rstrip())
    except (ValueError, AttributeError, TypeError):
        labels = []
    if not labels:
        try:
            opts = json.loads(row.get("options") or "[]")
        except (ValueError, TypeError):
            opts = []
        labels = [f"{i}. {o}" for i, o in enumerate(opts, 1)]
    return labels


def _digest_entry(kind, row):
    """One card's block inside the digest."""
    if kind == "qnr":
        return (f"- Questionnaire {row['id']} from {row['from_agent']}: {row['title']} "
                f"({row['question_count']} questions)")
    if row.get("kind") == "secret_form":
        return f"- {row['id']} from {row['from_agent']}: {push_text(row)}\n    {SECRET_FORM_ANSWER}"
    labels = _card_option_labels(row)
    opts = "; ".join(labels) if labels else "(no options)"
    return (f"- {row['id']} from {row['from_agent']}: {row.get('question') or ''}\n"
            f"    Options: {opts}")


def _tg_digest_text(items):
    """ONE Telegram for many qualifying cards (gm msg_083b5273 (1))."""
    lines = [
        f"ESCALATION DIGEST — your phone has been off Tailscale, so the OrchestraOS pushes "
        f"could not reach you. {len(items)} pending decision(s):",
        "",
    ]
    for kind, row in items:
        lines.append(_digest_entry(kind, row))
        lines.append("")
    secret = [kind != "qnr" and row.get("kind") == "secret_form" for kind, row in items]
    if all(secret):                        # nothing here can be answered by a reply
        lines.append("To answer: reconnect Tailscale. " + SECRET_FORM_ANSWER)
    else:
        lines.append("To answer: reconnect Tailscale and open OrchestraOS (all are still pending), "
                     "or reply to this message with '<card id>: <option>' per card and the GM will relay it.")
        if any(secret):
            lines.append("That reply is only for a card that is not a secure form. A secure form is answered only "
                         "in its form on the OrchestraOS dashboard. Never send the secret in a message.")
    return "\n".join(lines)


def escalate_offtailnet(store, qstore, status, tg_state, send=None, max_singles=None):
    """While the phone is off-tailnet, escalate every pending row that has NOT
    yet been escalated (sidecar key `escalate:<key>`, stamped only on ok):
    <= max_singles qualifying rows => one FULL card each; more => ONE digest
    listing all of them (each card's key stamped on the digest's ok). Returns
    the escalated keys."""
    done = []
    if not status.get("off_tailnet"):
        return done
    max_singles = ESCALATION_DIGEST_MAX_SINGLES if max_singles is None else max_singles
    send = send or _tg_send
    pending = [("approval", r, f"escalate:approval:{r['id']}") for r in store.pending_to_notify()]
    pending += [("qnr", q, f"escalate:qnr:{q['id']}") for q in qstore.list_pending()]
    todo = [(k, r, key) for k, r, key in pending if not tg_state.get(key, {}).get("sent_at")]
    if not todo:
        return done
    reason = status.get("reason")
    if len(todo) > max_singles:
        text = _tg_digest_text([(k, r) for k, r, _ in todo])
        ok = False
        try:
            ok = bool(send(text))
        except Exception as e:  # noqa: BLE001
            print(f"[approval_notify] telegram digest failed: {e}", file=sys.stderr)
        ids = ", ".join(r["id"] for _, r, _ in todo)
        _escalation_log(f"off_tailnet ({reason}) -> ONE digest telegram for {len(todo)} card(s) "
                        f"[{ids}]: {'escalated' if ok else 'SEND FAILED, will retry'}")
        if ok:
            import time as _t
            now = _t.time()
            for _, _, key in todo:
                tg_state[key] = {"sent_at": now, "digest": True}
                done.append(key)
        return done
    for kind, row, key in todo:
        text = _tg_full_card_text(row) if kind == "approval" else _tg_full_card_text_qnr(row)
        ok = notify_telegram(key, text, state=tg_state, send=send)
        label = row["id"] if kind == "approval" else f"qnr {row['id']}"
        _escalation_log(f"off_tailnet ({reason}) -> full-card telegram for {label} "
                        f"from {row['from_agent']}: {'escalated' if ok else 'SEND FAILED, will retry'}")
        if ok:
            done.append(key)
    return done


def _default_ntfy_publish(payload):
    token = ntfy_token()
    if not token:
        raise RuntimeError("ntfy token missing (~/.config/jarvis/ntfy-token) — refusing to push unauthenticated")
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    _http_post(NTFY_BASE, headers, json.dumps(payload))
    return True


def _already_pushed_ids(store, qstore):
    """Pending rows whose FIRST ntfy push already happened (notified_at set).
    Captured BEFORE the beat's normal notify loop so 'pushed before the return'
    is a set membership, not a wall-clock comparison against DB stamps."""
    ids = {r["id"] for r in store.pending_to_notify() if r.get("notified_at")}
    ids |= {q["id"] for q in qstore.list_pending() if q.get("notified_at")}
    return ids


def refire_on_return(store, qstore, status, state_path=None, publish=None, now=None,
                     candidates=None):
    """Track the phone's off/on across beats in a sidecar. On the off->on
    transition stamp `return_at` and freeze `targets` = the still-pending rows
    that were pushed BEFORE this beat (candidates); then re-fire the ntfy push
    for each target once per return (retrying a failed publish on later beats).
    A row first pushed on/after the return is the normal loop's push — never
    doubled. Returns re-fired ids."""
    import time as _t
    now = _t.time() if now is None else now
    state_path = state_path or _tailnet_state_path()
    publish = publish or _default_ntfy_publish
    candidates = _already_pushed_ids(store, qstore) if candidates is None else set(candidates)
    st = _load_tg_state(state_path)             # same tolerant loader/shape
    was_off = bool(st.get("off"))
    is_off = bool(status.get("off_tailnet"))
    if is_off and not was_off:
        st["off_since"] = now
        _escalation_log(f"phone OFF tailnet ({status.get('reason')}) — pushes will not reach it; "
                        f"full-card telegram escalation armed")
    if was_off and not is_off:
        st["return_at"] = now
        st["targets"] = sorted(candidates)
        off_for = int(now - float(st.get("off_since") or now))
        _escalation_log(f"phone RETURNED to tailnet after {off_for}s — re-firing ntfy for "
                        f"{len(candidates)} still-pending card(s) pushed while away")
    st["off"] = is_off
    fired = []
    targets = st.get("targets") or []
    if not is_off and targets:
        rows = {r["id"]: ("approval", r) for r in store.pending_to_notify()}
        rows.update({q["id"]: ("qnr", q) for q in qstore.list_pending()})
        remaining = []
        for rid in targets:
            if rid not in rows:
                continue                                  # answered/vanished — drop
            kind, row = rows[rid]
            d = _policy_gate("approval" if kind == "approval" else "qnr", row, store if kind == "approval" else qstore)
            if d == notify_policy.SUPPRESSED:
                continue                                  # the person does not want it: dropped, never re-fired
            if d == notify_policy.QUIET:
                remaining.append(rid)                     # quiet hours: asked again on a later beat
                continue
            try:
                payload = build_payload(row, ntfy_token() or "") if kind == "approval" else build_qnr_payload(row)
                ok = bool(publish(payload))
            except Exception as e:  # noqa: BLE001
                ok = False
                _escalation_log(f"return refire {rid} FAILED: {e} (will retry next beat)")
            if ok:
                fired.append(rid)
                _escalation_log(f"return refire ntfy for {rid} from {row['from_agent']}: ok")
            else:
                remaining.append(rid)
        st["targets"] = remaining
    _save_tg_state(state_path, st)
    return fired


def stamp_outrun_skips(store=None):
    """Auditability stamp (v3 msg_1a926229, from the 07:24 field case): a row
    that left 'pending' with notified_at still NULL was OUTRUN (the operator's
    poll-tap beat the minute-cron push) — stamp notify_skipped so a tracer
    never reads the NULL as a silent push failure. Idempotent, read-mostly."""
    store = store or ApprovalStore()
    c = store._conn()
    try:
        from datetime import datetime, timezone
        c.execute("UPDATE approval_requests SET notify_skipped=? "
                  "WHERE status != 'pending' AND notified_at IS NULL "
                  "AND notify_skipped IS NULL AND answered_at IS NOT NULL",
                  [f"answered-before-push@{datetime.now(timezone.utc).isoformat()}"])
        c.commit()
    finally:
        c.close()


def quiet_summary_payload(n):
    return {"topic": NTFY_APPROVALS_TOPIC, "title": "OrchestraOS", "message": f"{n} things waited during quiet hours",
            "priority": 4}


def quiet_summary(store, qstore, publish=None):
    """Quiet hours have ended for more than QUIET_SUMMARY_OVER held cards: ONE push saying how many waited, and every
    one of them marked sent (they are all in the app). Fewer go out one by one through the normal loop. Returns the
    ids covered by the summary ([] when none was sent)."""
    held = [("approval", r) for r in store.pending_to_notify() if not r.get("notified_at") and _held(r)]
    held += [("qnr", q) for q in qstore.list_pending() if not q.get("notified_at") and _held(q)]
    due = [(k, r) for k, r in held if notify_policy.decision("needs_me", r.get("from_agent")) == notify_policy.OK]
    if len(due) <= QUIET_SUMMARY_OVER:
        return []
    publish = publish or _default_ntfy_publish
    try:
        ok = bool(publish(quiet_summary_payload(len(due))))
    except Exception as e:  # noqa: BLE001 — retried on the next beat
        print(f"[approval_notify] quiet-hours summary failed: {e}", file=sys.stderr)
        ok = False
    if not ok:
        return []
    for k, r in due:
        (store if k == "approval" else qstore).set_notified(r["id"])
    return [r["id"] for _, r in due]


def cron_backstop(store=None, qstore=None, tg_send=None, tg_state_path=None,
                  tailnet_status=None, tailnet_state_path=None, ntfy_publish=None, now=None):
    """Notify NEW pending rows once; backstop covers MISSED pushes only.
    R8 (F2): the expiry sweep is RETIRED — pending rows never auto-expire; they
    end answered/resumed or discarded (the operator), and the queue is priority-sorted.
    the operator ruling 2026-08-14: EXACTLY ONE ntfy per approval request. Skip rows that
    already have notified_at (notify() stamps it on a successful push), so a
    pending row that sits unanswered is NOT re-pushed every cron beat. A failed
    first push leaves notified_at NULL → retried next beat until delivered.

    S3 item 2: a SECOND, per-channel-deduped Telegram pass fires one ping per
    pending row independent of ntfy's notified_at, so a row whose ntfy fired
    inline still gets its Telegram (and neither channel re-spams on the other's
    failure). store/qstore/tg_send/tg_state_path injectable for tests."""
    store = store or ApprovalStore()
    qstore = qstore or QuestionnaireStore()
    # Off-tailnet (msg_c5757395): status + "already pushed before this beat"
    # are captured FIRST so the return re-fire never doubles a push the normal
    # loop below makes on the same beat.
    status = tailnet_status if tailnet_status is not None else phone_tailnet_status(now=now)
    pre_pushed = _already_pushed_ids(store, qstore)
    quiet_summary(store, qstore, publish=ntfy_publish)
    for row in store.pending_to_notify():
        if row.get("notified_at") or _suppressed(row):
            continue                                  # pushed once, or the person did not want it — never re-spam
        try:
            notify(row["id"], store=store)
        except Exception as e:  # noqa: BLE001 — never let one bad row kill the sweep
            print(f"[approval_notify] {row['id']} failed: {e}", file=sys.stderr)
    # Questionnaires (spec §5): backstop covers MISSED pushes only (notified_at
    # unstamped) — the container card re-surfaces via the priority-sorted queue,
    # so re-pushing every cron run would just be spam.
    for q in qstore.list_pending():
        if q.get("notified_at") or _suppressed(q):
            continue
        try:
            notify_questionnaire(q["id"], store=qstore)
        except Exception as e:  # noqa: BLE001
            print(f"[approval_notify] qnr {q['id']} failed: {e}", file=sys.stderr)

    # Telegram channel (S3 item 2) — one ping per pending row, per-channel dedup,
    # pruned when a row leaves pending so the sidecar stays bounded.
    tg_state_path = tg_state_path or TG_NOTIFY_STATE
    tg_state = _load_tg_state(tg_state_path)
    live_keys = set()
    for row in store.pending_to_notify():
        key = f"approval:{row['id']}"
        live_keys.add(key)
        notify_telegram(key, _tg_text_for_approval(row), state=tg_state, send=tg_send)
    for q in qstore.list_pending():
        key = f"qnr:{q['id']}"
        live_keys.add(key)
        notify_telegram(key, _tg_text_for_qnr(q), state=tg_state, send=tg_send)
    # Off-tailnet (msg_c5757395), pass A: log the off/on transition and, on a
    # return, re-fire ntfy for the cards pushed while the phone was away.
    try:
        refire_on_return(store, qstore, status, state_path=tailnet_state_path,
                         publish=ntfy_publish, now=now, candidates=pre_pushed)
    except Exception as e:  # noqa: BLE001 — never let it kill the beat
        _escalation_log(f"return-refire pass FAILED: {e}")
    # Pass B: while off, the FULL card over Telegram; same sidecar, `escalate:`
    # keys, same ok-only stamping as the stub channel.
    try:
        escalate_offtailnet(store, qstore, status, tg_state, send=tg_send)
    except Exception as e:  # noqa: BLE001
        _escalation_log(f"escalation pass FAILED: {e}")
    for k in list(tg_state.keys()):
        base = k[len("escalate:"):] if k.startswith("escalate:") else k
        if base not in live_keys:
            del tg_state[k]                           # prune answered/vanished rows
    _save_tg_state(tg_state_path, tg_state)

# ---------------------------------------------------------------------------
# D2 — permission-prompt notify backstop (DEC-1786758700 + the operator 2-push amendment)
# ---------------------------------------------------------------------------
# Native permission prompts are NOT ledger rows (they surface as read-time
# pseudo-rows on /pending-approvals, answered via /agent-key). So they have no
# `notified_at` column — this backstop keeps its OWN durable per-op_key state so
# an unwatched agent stuck on a permission prompt is still discoverable, WITHOUT
# creating a durable answerable row.
#
# HARD CAP 2 pushes/op_key (the operator ruling 2026-08-15):
#   #1 — prompt persists > PERM_PUSH1_DELAY_S (60s), no push yet.
#   #2 — SAME op_key still pending at the next 08:00 America/New_York, AND it was
#        already stuck before that 08:00 (overnight-persisted). One re-surface so
#        an overnight blocker is the first thing the operator sees.
#   then SILENCE — never a third.
# Dedup RESETS when the prompt clears: an op_key absent from the live scan is
# dropped from state, so a fresh same-shaped prompt (same op_key = hash of
# session+question) is push-eligible again instead of being permanently silenced
# by a stale mark (the op_key-collision fix flagged pre-build).

PERM_PUSH1_DELAY_S = 60
_PERM_STATE_DEFAULT = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "..", "state", "perm-notify-state.json")


def _load_perm_state(path):
    try:
        with open(path) as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (FileNotFoundError, ValueError):
        return {}


def _save_perm_state(path, state):
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    tmp = f"{path}.tmp"
    with open(tmp, "w") as f:
        json.dump(state, f)
    os.replace(tmp, path)   # atomic — never a torn read on a concurrent cron beat


def _today_0800_et(now_epoch):
    """Epoch of 08:00 America/New_York on the ET calendar day containing now."""
    from datetime import datetime
    from zoneinfo import ZoneInfo
    et = ZoneInfo("America/New_York")
    now_et = datetime.fromtimestamp(now_epoch, et)
    return now_et.replace(hour=8, minute=0, second=0, microsecond=0).timestamp()


def _read_instance_n(ledger, sess, digest):
    """READ instance_n for (sess,digest) from the gateway-owned instance ledger.
    The gateway is the sole WRITER (DEC-1786771513 §4.5); the D2 cron only reads,
    so prompt #2 (a distinct instance) gets its own op_key + 2-push budget. Falls
    back to 1 when absent (fail-open; a stale/missing read at worst merges #1/#2's
    budget = the bounded gap the operator ACCEPTED as D-A)."""
    e = ledger.get(f"{sess}|{digest}")
    try:
        n = int(e.get("instance_n", 1)) if isinstance(e, dict) else 1
    except (TypeError, ValueError):
        return 1
    # The prompt is on screen now (the scan only asks for present prompts). A ledger entry still "gone" means it was
    # answered or went away and has been asked again before any gateway read: the gateway's own rule
    # (watch_gateway._instance_step: gone + present -> instance_n + 1) makes that a new instance, so this row
    # gets its own push and Telegram budget instead of reusing the answered one's (PR #793 r4).
    return n + 1 if isinstance(e, dict) and e.get("phase") == "gone" else n


def _scan_permission_prompts():
    """Live fleet scan -> {op_key: {"agent","question"}} for every session at a
    native permission prompt. FAIL-OPEN: any error -> {} (never crash the beat).
    op_key = menu:<sess>:<digest>:<instance_n> — the instance_n (read from the
    gateway-owned ledger) makes consecutive same-question prompts distinct op_keys
    so each gets its own 2-push budget (DEC-1786771513)."""
    import hashlib, importlib.util, subprocess
    out = {}
    try:
        here = os.path.dirname(os.path.abspath(__file__))
        spec = importlib.util.spec_from_file_location(
            "agent_status", os.path.join(here, "agent-status.py"))
        A = importlib.util.module_from_spec(spec); spec.loader.exec_module(A)
        ledger = _read_instance_ledger()
        r = subprocess.run(["tmux", "list-sessions", "-F", "#{session_name}"],
                           capture_output=True, text=True, timeout=5)
        for sess in (s for s in r.stdout.splitlines() if s.strip()):
            try:
                st = A.get_agent_status(sess)
                menu = st.get("pending_menu") if isinstance(st, dict) else None
                if isinstance(menu, dict) and menu.get("kind") == "permission":
                    q = menu.get("question") or ""
                    from menu_bridge_core import menu_identity   # the gateway's _perm_digest rule
                    digest = hashlib.sha256(
                        (sess + "|" + menu_identity(q, menu.get("context") or "")).encode()).hexdigest()[:16]
                    n = _read_instance_n(ledger, sess, digest)
                    out[f"menu:{sess}:{digest}:{n}"] = {"agent": sess, "question": q}
            except Exception as e:  # noqa: BLE001 — one bad session never sinks the scan
                print(f"[approval_notify] perm scan skip {sess}: {e}", file=sys.stderr)
    except Exception as e:  # noqa: BLE001 — fail open
        print(f"[approval_notify] perm scan failed: {e}", file=sys.stderr)
        return {}
    return out


def _read_instance_ledger():
    """Read the gateway-owned instance ledger (read-only from the D2 cron).
    FAIL-OPEN: missing/corrupt -> {} so the backstop still runs on base identity."""
    import json as _json
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                        "..", "state", "perm-instance-ledger.json")
    try:
        with open(path) as f:
            d = _json.load(f)
        return d if isinstance(d, dict) else {}
    except (FileNotFoundError, ValueError, OSError):
        return {}


def _perm_identity(session):
    """seat_id / provider / provider_session_id / generation of the agent on `session`, from the
    registry. Never raises: provenance must not stop a push."""
    try:
        import card_provenance
        return card_provenance.source_identity(session)
    except Exception as e:  # noqa: BLE001
        print(f"[approval_notify] perm provenance failed for {session}: {e}", file=sys.stderr)
        return {}


def _send_perm_push(agent, question, kind):
    """Notify-only push (no action buttons — permission prompts answer in the app
    via /agent-key, an ntfy quick-action would 400). Reuses tg-notify.sh (the operator's
    verified Telegram path)."""
    import subprocess
    here = os.path.dirname(os.path.abspath(__file__))
    if kind == "overnight":
        text = f"PERMISSION NEEDED (still stuck overnight) — {agent}: {question} — open OrchestraOS to answer."
    elif kind == "escalate":
        text = f"PERMISSION STILL NEEDED — {agent}: {question} — still waiting, open OrchestraOS to answer."
    else:
        text = f"PERMISSION NEEDED — {agent}: {question} — open OrchestraOS to answer."
    subprocess.run(["bash", os.path.join(here, "tg-notify.sh"), text],
                   capture_output=True, text=True, timeout=15)


def _perm_direct_push(op_key, session):
    """APNs for a live permission prompt (ITEM 0 d). The claim notify.apns is keyed on op_key
    (menu:<session>:<digest>:<n>) and covers two senders racing; once-per-row is _perm_apns_beat's sidecar plus the
    done ledger row. The gateway re-reads the screen and refuses when that instance is no longer the one up."""
    perm_key = ":".join(op_key.rsplit(":", 2)[1:])
    return _direct_push("perm_session", op_key, body={"perm_session": session, "perm_key": perm_key})


APNS_FORGET_AFTER_BEATS = 3   # a row's push is forgotten only after this many beats without the prompt


PERM_PUSHED_RECENT_S = 600   # a done push this recent stands for this sighting; older = a re-asked prompt


def _perm_already_pushed(op_key, now=None):
    """A RECENT done notify.apns ledger row for this row: pushed by an overlapping beat (a done row does not block a
    new claim, so it is checked first, as repush_notify does). Only within PERM_PUSHED_RECENT_S: the same instance
    asked again later is a new prompt to the person and may push again."""
    import time as _time
    from datetime import datetime, timezone
    now = _time.time() if now is None else now
    try:
        L = _ledger()
        h = L.canonical_hash("notify.apns", {"card_id": op_key})
        for r in L.show(action_hash=h):
            if r.get("state") != "done":
                continue
            ts = datetime.fromisoformat(str(r.get("finished_at") or r.get("updated_at")))
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=timezone.utc)
            if now - ts.timestamp() <= PERM_PUSHED_RECENT_S:
                return True
        return False
    except Exception:  # noqa: BLE001 -- an unreadable ledger falls back to the sidecar alone
        return False


def _perm_apns_beat(state_path, present, now, apns, actions, decide=None, pushed_before=None):
    """APNs for each stuck permission prompt, ONCE per row (op_key). A sidecar (<state>.apns), saved after every push,
    plus the done notify.apns ledger row remember what was pushed, so neither a Telegram failure (push1 retries), a
    one-beat scan miss (backstop state dropped) nor an overlapping beat pushes the same row again. A row is forgotten
    after APNS_FORGET_AFTER_BEATS beats without it, so the same instance asked again later can push.
    Settings > Notifications applies as for every card push (notify_policy "needs_me"): suppressed = handled, never
    pushed; quiet = not now, pushed once quiet hours end if it is still up. Never raises."""
    decide = decide or (lambda agent: notify_policy.decision("needs_me", agent))
    pushed_before = pushed_before or _perm_already_pushed
    path = state_path + ".apns"
    try:
        sent = {k: v for k, v in _load_perm_state(path).items() if isinstance(v, dict)}
        for k in list(sent):
            if k in present:
                sent[k]["absent"] = 0
            else:
                sent[k]["absent"] = int(sent[k].get("absent", 0)) + 1
                if sent[k]["absent"] >= APNS_FORGET_AFTER_BEATS:
                    del sent[k]
        _save_perm_state(path, sent)
        for op_key, meta in present.items():
            if op_key in sent or not meta.get("_due"):
                continue
            d = decide(meta["agent"])
            if d == notify_policy.QUIET:
                continue
            if d == notify_policy.SUPPRESSED or pushed_before(op_key):
                sent[op_key] = {"at": now, "absent": 0, "why": "suppressed" if d == notify_policy.SUPPRESSED else "done"}
                _save_perm_state(path, sent)
                continue
            try:
                pushed = apns(op_key, meta["agent"])
            except Exception as e:  # noqa: BLE001 -- an APNs fault never costs the Telegram line
                print(f"[approval_notify] perm apns {op_key} failed: {type(e).__name__}", file=sys.stderr)
                continue
            if pushed and pushed != STOP:
                sent[op_key] = {"at": now, "absent": 0}
                _save_perm_state(path, sent)
                actions.append((op_key, "apns"))
    except Exception as e:  # noqa: BLE001 -- the backstop's own state is saved after this, whatever happens here
        print(f"[approval_notify] perm apns beat failed: {type(e).__name__}", file=sys.stderr)


def permission_backstop(now=None, state_path=None, scan=None, send=None, apns=None):
    """One cron beat of the D2 permission backstop. Pure-ish: now/scan/send/state
    are injectable for tests. Returns the list of (op_key, "push1"|"push2") fired
    this beat. See module header for the 2-push cap + reset semantics."""
    import time as _time
    now = _time.time() if now is None else now
    state_path = state_path or _PERM_STATE_DEFAULT
    scan = scan or _scan_permission_prompts
    send = send or _send_perm_push
    apns = apns or _perm_direct_push

    try:
        present = scan()
    except Exception as e:  # noqa: BLE001 — fail open, do not touch state
        print(f"[approval_notify] perm backstop scan failed: {e}", file=sys.stderr)
        return []

    state = _load_perm_state(state_path)
    actions = []

    # RESET: drop op_keys no longer present (prompt answered/vanished) so a fresh
    # same-op_key prompt starts clean and is push-eligible again.
    for k in list(state.keys()):
        if k not in present:
            del state[k]

    for op_key, meta in present.items():
        if op_key not in state:
            # A newly seen prompt: record, at this moment, the agent it came from (card_provenance).
            state[op_key] = {"agent": meta["agent"], "question": meta["question"],
                             "first_seen": now, "push1_at": None, "push2_at": None,
                             **_perm_identity(meta["agent"])}
        st = state[op_key]
        # PUSH #1 — persisted past the delay, not yet pushed.
        if st.get("push1_at") is None:
            if (now - st["first_seen"]) >= PERM_PUSH1_DELAY_S:
                try:
                    send(meta["agent"], meta["question"], "stuck")
                    st["push1_at"] = now; actions.append((op_key, "push1"))
                except Exception as e:  # noqa: BLE001
                    print(f"[approval_notify] perm push1 {op_key} failed: {e}", file=sys.stderr)
            continue   # never push1 and push2 in the same beat
        # PUSH #2 — morning re-surface, overnight-persisted only, ceiling 2.
        if st.get("push2_at") is None:
            t0800 = _today_0800_et(now)
            if now >= t0800 and st["push1_at"] < t0800:
                try:
                    send(meta["agent"], meta["question"], "overnight")
                    st["push2_at"] = now; actions.append((op_key, "push2"))
                except Exception as e:  # noqa: BLE001
                    print(f"[approval_notify] perm push2 {op_key} failed: {e}", file=sys.stderr)

    _save_perm_state(state_path, state)
    _perm_apns_beat(state_path, {k: {**m, "_due": k in state and (now - state[k]["first_seen"]) >= PERM_PUSH1_DELAY_S}
                                 for k, m in present.items()}, now, apns, actions)   # after Telegram and the save: a slow gateway delays neither
    return actions


# ---------------------------------------------------------------------------
# S3 item 4 — permission durable-resume/escalation (spec §2.5 + guards d/e)
# ---------------------------------------------------------------------------
# The 2-push cap goes SILENT after 2 notifies — an ignored permission prompt then
# dies even though the agent is still parked. This SLA-based durable record keeps
# escalating on the approval cadence (ESCALATE_REPEAT_MINUTES) until the prompt is
# answered or vanishes — "work continues" requires the loop to close even when
# the operator is away. It is SIDECAR-ONLY (guard d: it creates NO ledger row, so it never
# duplicates the read-time permission pseudo-row — the single surface row is that
# pseudo-row). Guard e: an op_key absent from the scan (answered/vanished) clears
# its record IMMEDIATELY, so the escalator never false-fires on a resolved prompt.
# SHIPS DISABLED (perm-durable-config.json enabled:false) → the 2-push
# permission_backstop stays the default until gm flips it.

PERM_DURABLE_CONFIG = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "..", "state", "perm-durable-config.json")
PERM_DURABLE_STATE_DEFAULT = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "..", "state", "perm-durable-state.json")
PERM_ESCALATE_REPEAT_S = ESCALATE_REPEAT_MINUTES * 60


def _perm_durable_enabled(path=None):
    """gm-owned flag. Missing/broken -> False (fall back to the 2-push cap)."""
    path = path or PERM_DURABLE_CONFIG
    try:
        with open(path) as f:
            d = json.load(f)
        return bool(d.get("enabled")) if isinstance(d, dict) else False
    except (FileNotFoundError, ValueError, OSError):
        return False


def permission_durable_backstop(now=None, state_path=None, scan=None, send=None,
                                push1_delay_s=PERM_PUSH1_DELAY_S,
                                escalate_repeat_s=None, apns=None):
    """One beat of the SLA-based permission escalator. Push #1 once the prompt has
    persisted past push1_delay_s, then re-escalate every escalate_repeat_s while
    it is still present (UNCAPPED — the differentiator from the 2-push cap). Guard
    e clears any op_key no longer present. Sidecar-only (guard d): no ApprovalStore,
    no ledger row. now/scan/send/state injectable for tests. Returns the list of
    (op_key, "push1"|"escalate") fired this beat."""
    import time as _time
    now = _time.time() if now is None else now
    state_path = state_path or PERM_DURABLE_STATE_DEFAULT
    scan = scan or _scan_permission_prompts
    send = send or _send_perm_push
    apns = apns or _perm_direct_push
    escalate_repeat_s = (PERM_ESCALATE_REPEAT_S if escalate_repeat_s is None
                         else escalate_repeat_s)

    try:
        present = scan()
    except Exception as e:  # noqa: BLE001 — fail open, do not touch state
        print(f"[approval_notify] perm durable scan failed: {e}", file=sys.stderr)
        return []

    state = _load_perm_state(state_path)
    fired = []

    # GUARD e: drop op_keys no longer present (answered/vanished) — immediate clear
    # so the escalator never false-fires on a resolved prompt, and a fresh
    # same-op_key prompt starts clean.
    for k in list(state.keys()):
        if k not in present:
            del state[k]

    for op_key, meta in present.items():
        st = state.setdefault(op_key, {"agent": meta["agent"], "question": meta["question"],
                                       "first_seen": now, "notified_at": None,
                                       "last_escalated_at": None, "escalations": 0})
        # PUSH #1 — persisted past the delay, not yet notified.
        if st.get("notified_at") is None:
            if (now - st["first_seen"]) >= push1_delay_s:
                try:
                    send(meta["agent"], meta["question"], "stuck")
                    st["notified_at"] = now
                    st["last_escalated_at"] = now
                    fired.append((op_key, "push1"))
                except Exception as e:  # noqa: BLE001
                    print(f"[approval_notify] perm durable push1 {op_key} failed: {e}", file=sys.stderr)
            continue                                   # never push1 + escalate same beat
        # RE-ESCALATE — SLA cadence, uncapped, while the prompt is still present.
        last = st.get("last_escalated_at") or st["notified_at"]
        if (now - last) >= escalate_repeat_s:
            try:
                send(meta["agent"], meta["question"], "escalate")
                st["last_escalated_at"] = now
                st["escalations"] = st.get("escalations", 0) + 1
                fired.append((op_key, "escalate"))
            except Exception as e:  # noqa: BLE001
                print(f"[approval_notify] perm durable escalate {op_key} failed: {e}", file=sys.stderr)

    _save_perm_state(state_path, state)
    _perm_apns_beat(state_path, {k: {**m, "_due": k in state and (now - state[k]["first_seen"]) >= push1_delay_s}
                                 for k, m in present.items()}, now, apns, fired)   # after Telegram and the save: a slow gateway delays neither
    return fired


if __name__ == "__main__":
    cron_backstop()
    stamp_outrun_skips()
    # S3 item 4: SLA escalation when armed; else the 2-push cap (ship-disabled).
    if _perm_durable_enabled():
        permission_durable_backstop()
    else:
        permission_backstop()
