"""apns_sender.py — direct APNs delivery for cards: the sender docs/tracks/08-push-without-ntfy.md left to build.

One push per card to the tokens the app registered through the gateway's PUT /push/token (push_tokens.py), sent
with the install's own APNs key (token auth, HTTP/2). The gateway holds the sender (watch_gateway POST /push/send),
so one process keeps the provider token, the connection and the burst count; approval_notify asks it.

Config by reference, `[push]` in orchestra.toml, each field overridden by its env var:
  delivery  direct | relay | none           ORCHESTRA_PUSH_DELIVERY   (anything else: none)
  key_path  the .p8 key file (mode 0600)    ORCHESTRA_APNS_KEY_PATH
  key_id    the key's 10-character id       ORCHESTRA_APNS_KEY_ID
  team_id   the Apple team id               ORCHESTRA_APNS_TEAM_ID
Nothing is assumed: no key path, id or team is defaulted. The key is read when a provider token is minted and never
logged; results name a token by fingerprint only.

The push deep-links to the card (orchestra://card/<id>); it carries no answer URL or credential (the track's rule:
the app answers in the app). Every registered device is alerted, the watch included, each on its own token and
topic: a phone's alert reaches a worn watch only while the phone is locked (choose_targets).

`cryptography` (ES256) and `httpx[http2]` are imported only when a push is sent.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import stat
import threading
import time
from dataclasses import dataclass
from pathlib import Path

DELIVERIES = ("direct", "relay", "none")
HOSTS = {"production": "api.push.apple.com", "sandbox": "api.sandbox.push.apple.com"}
#: Apple: a provider token is good for an hour, and refreshing it more than once every 20 minutes is refused.
TOKEN_TTL_S = 50 * 60
#: The alert body is cut to keep the whole payload well under APNs' 4 KB.
BODY_MAX = 1000
MAX_PAYLOAD_BYTES = 4096                 # APNs refuses a larger alert payload (PayloadTooLarge): the card gets no push
LABEL_MAX = 200                         # an option button's label (the app shortens it further to fit)
SUMMARY_COLLAPSE_ID = "orchestra-burst"
PHONE_PLATFORMS = ("iphone", "ipad")

_ENV = {"delivery": "ORCHESTRA_PUSH_DELIVERY", "key_path": "ORCHESTRA_APNS_KEY_PATH",
        "key_id": "ORCHESTRA_APNS_KEY_ID", "team_id": "ORCHESTRA_APNS_TEAM_ID"}


@dataclass(frozen=True)
class PushConfig:
    delivery: str = "none"
    key_path: str = ""
    key_id: str = ""
    team_id: str = ""

    def problem(self) -> str | None:
        """Why this install cannot send direct pushes, or None when it can."""
        if self.delivery != "direct":
            return "delivery_not_direct"
        if not self.key_id:
            return "key_id_missing"
        if not self.team_id:
            return "team_id_missing"
        try:
            st = os.stat(self.key_path) if self.key_path else None
        except OSError:
            st = None
        if st is None or not stat.S_ISREG(st.st_mode) or not os.access(self.key_path, os.R_OK):
            return "key_unreadable"
        if st.st_mode & 0o077:
            return "key_mode"
        return None


def _read_toml() -> dict:
    root = Path(os.environ.get("ORCHESTRA_ROOT") or Path(__file__).resolve().parent.parent)
    path = Path(os.environ.get("ORCHESTRA_CONFIG") or root / "orchestra.toml")
    try:
        import tomllib
        with path.open("rb") as f:
            return tomllib.load(f)
    except (OSError, ValueError):
        return {}


def load_config(raw: dict | None = None, env=None) -> PushConfig:
    """The install's push config: `[push]` in orchestra.toml (or `raw`), each field overridden by its env var."""
    env = os.environ if env is None else env
    raw = _read_toml() if raw is None else raw
    sec = raw.get("push") if isinstance(raw, dict) else None
    sec = sec if isinstance(sec, dict) else {}
    got = {}
    for field, var in _ENV.items():
        v = env.get(var)
        if v is None or not str(v).strip():
            v = sec.get(field, "")
        got[field] = str(v).strip() if isinstance(v, (str, int)) else ""
    delivery = got["delivery"].lower()
    got["delivery"] = delivery if delivery in DELIVERIES else "none"
    got["key_path"] = os.path.expanduser(got["key_path"]) if got["key_path"] else ""
    return PushConfig(**got)


def _b64u(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def _es256_jwt(key_pem: bytes, key_id: str, team_id: str, iat: int) -> str:
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
    key = serialization.load_pem_private_key(key_pem, password=None)
    head = _b64u(json.dumps({"alg": "ES256", "kid": key_id}, separators=(",", ":")).encode())
    claims = _b64u(json.dumps({"iss": team_id, "iat": iat}, separators=(",", ":")).encode())
    r, s = decode_dss_signature(key.sign(f"{head}.{claims}".encode(), ec.ECDSA(hashes.SHA256())))
    return f"{head}.{claims}.{_b64u(r.to_bytes(32, 'big') + s.to_bytes(32, 'big'))}"


class ProviderToken:
    """The APNs provider token (an ES256 JWT), minted from the key file and reused for TOKEN_TTL_S."""

    def __init__(self, cfg: PushConfig, clock=time.time):
        self._cfg, self._clock = cfg, clock
        self._jwt, self._iat = None, 0
        self._lock = threading.Lock()     # two sends at expiry must not both mint (429 TooManyProviderTokenUpdates)

    def get(self) -> str:
        with self._lock:
            now = int(self._clock())
            if self._jwt is None or now - self._iat >= TOKEN_TTL_S:
                self._jwt = _es256_jwt(Path(self._cfg.key_path).read_bytes(), self._cfg.key_id, self._cfg.team_id,
                                       now)
                self._iat = now
            return self._jwt

    def invalidate(self) -> None:
        with self._lock:
            self._jwt = None


def fingerprint(token: str) -> str:
    """How a result or a log line names a device token: never the token itself."""
    return hashlib.sha256(str(token).encode()).hexdigest()[:12]


def _cut(text: str, limit: int = BODY_MAX) -> str:
    text = str(text or "").strip()
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


def card_payload(card: dict) -> dict:
    """The APNs body for one card: who asks and what, its action category (card_category), a thread per agent, a deep
    link to the card. A card.options card also carries its option buttons (n = the option_n the answer route takes);
    card.options and card.words carry whether the card takes the agent's own words."""
    body = {
        "aps": {"alert": {"title": _cut(card.get("title") or card.get("agent") or "Orchestra"),
                          "body": _cut(card.get("body"))},
                "category": card.get("category") or CATEGORY_OPEN, "thread-id": card.get("agent") or "orchestra",
                "sound": "default"},
        "card_id": card["id"], "kind": card["kind"], "deep_link": f"orchestra://card/{card['id']}",
    }
    plain = body["aps"]["alert"]["body"]
    if body["aps"]["category"] == CATEGORY_OPTIONS:
        body["options"] = [{"n": o["n"], "label": _cut(o["label"], LABEL_MAX)} for o in card.get("options") or []]
        # The numbered options close the alert body on their own line (gm 12-03): when the app's extension does not
        # run, iOS draws generic buttons, and this line says which is which. The app strips it (options_line).
        body["aps"]["alert"]["body"] = f"{plain}\n{options_line(body['options'])}" if plain else options_line(body["options"])
    if body["aps"]["category"] in (CATEGORY_OPTIONS, CATEGORY_WORDS):
        body["free_text"] = bool(card.get("free_text"))
    # Sized as sent (UTF-8, not ASCII-escaped): the numbered line goes first (the buttons still name themselves), then
    # buttons that do not fit (the card opens instead), then the body is shortened, so a card never loses its push to
    # its own buttons or words.
    if payload_bytes(body) > MAX_PAYLOAD_BYTES:
        body["aps"]["alert"]["body"] = plain
    if payload_bytes(body) > MAX_PAYLOAD_BYTES:
        body.pop("options", None)
        body.pop("free_text", None)
        body["aps"]["category"] = CATEGORY_OPEN
    alert = body["aps"]["alert"]
    while payload_bytes(body) > MAX_PAYLOAD_BYTES and (len(alert["body"]) > 40 or len(alert["title"]) > 40):
        key = "body" if len(alert["body"]) >= len(alert["title"]) else "title"
        alert[key] = _cut(alert[key], max(40, len(alert[key]) // 2))
    return body


def options_line(options: list[dict]) -> str:
    """The numbered options as one line, e.g. "1 Yes - 2 No - 3 Later": the last line of a card.options alert body."""
    return " - ".join(f"{o['n']} {o['label']}" for o in options)


def payload_body(payload: dict) -> str:
    """The exact JSON text sent to APNs (UTF-8: a non-ASCII character is its own bytes, not a 6-byte escape)."""
    return json.dumps(payload, separators=(",", ":"), ensure_ascii=False)


def payload_bytes(payload: dict) -> int:
    return len(payload_body(payload).encode("utf-8"))


def summary_payload(n: int, *, quiet: bool) -> dict:
    """The one push that stands for a burst's extra cards; later ones replace it on the device without a sound."""
    body = f"{n} more card is waiting" if n == 1 else f"{n} more cards are waiting"
    aps = {"alert": {"title": "Orchestra", "body": body}, "thread-id": "orchestra"}
    if not quiet:
        aps["sound"] = "default"
    return {"aps": aps, "deep_link": "orchestra://cards"}


# Notification action categories (the app registers the same five ids on the phone and the watch). Chosen here from
# the card row, by allow-list: anything not certain is card.open (the banner opens the card; no answer from the banner).
CATEGORY_APPROVE, CATEGORY_OPTIONS, CATEGORY_WORDS = "card.approve", "card.options", "card.words"
CATEGORY_TASK, CATEGORY_OPEN = "card.task", "card.open"
# The receipt after the register peer (friday) answered a card by voice: one action, Reopen, which posts to
# /approvals/{id}/reopen. An app that does not know this category shows the banner with no buttons.
CATEGORY_VOICE_RECEIPT = "card.voice_receipt"
_MENU_KEYS = {"options", "question"}            # a card an agent filed with --options: nothing captured from a screen


def carries_outward_action(row: dict) -> bool:
    """True when the card ROW says answering it runs something outward: the outward ledger's mirror (evidence.action,
    outward_ledger._mirror) or a signed reply send (evidence.send, written by `approval.py request --send-payload`,
    PR #763). The mirror is best effort, so banner_category also asks the ledger itself. Such a card is always opened
    and read; a banner button never answers it (review #767)."""
    try:
        ev = json.loads(row.get("evidence") or "null")
    except (TypeError, ValueError):
        return True                                    # unreadable evidence: not certain, so open the card
    return isinstance(ev, dict) and ("action" in ev or "send" in ev)


def card_category(row: dict) -> tuple[str, list[dict], bool]:
    """(category, option buttons, takes own words) for a card row.
    card.approve: a plain approval whose verbs are exactly approve/deny. card.task: a task for you (done/can't).
    card.options: a card an agent filed with 2-4 single-choice options (origin unset; its menu holds only options and
    the question). card.words: such a card with no option but the agent's own words. Everything else (a menu mirrored
    from an agent's screen, a safety gate, a grant, a permission prompt, more than 4 options, an unreadable row) is
    card.open."""
    kind = row.get("kind")
    if carries_outward_action(row):
        return CATEGORY_OPEN, [], False
    if kind == "human_task":
        return CATEGORY_TASK, [], False
    try:
        verbs = json.loads(row.get("options") or "null")
    except (TypeError, ValueError):
        verbs = None
    if kind is None and verbs == ["approve", "deny"]:
        return CATEGORY_APPROVE, [], False
    if kind != "menu" or row.get("origin"):
        return CATEGORY_OPEN, [], False
    try:
        menu = json.loads(row.get("menu") or "null")
    except (TypeError, ValueError):
        return CATEGORY_OPEN, [], False
    if not isinstance(menu, dict) or set(menu) - _MENU_KEYS or not isinstance(menu.get("options"), list):
        return CATEGORY_OPEN, [], False
    direct, words = [], False
    for o in menu["options"]:
        if not isinstance(o, dict) or not str(o.get("n") or "").strip() or not str(o.get("label") or "").strip():
            return CATEGORY_OPEN, [], False
        k = o.get("input_kind") or "direct"
        if k == "direct":
            direct.append({"n": str(o["n"]), "label": str(o["label"])})
        elif k == "free_text":
            words = True
        else:
            return CATEGORY_OPEN, [], False
    if 2 <= len(direct) <= 4:
        return CATEGORY_OPTIONS, direct, words
    if not direct and words:
        return CATEGORY_WORDS, [], True
    return CATEGORY_OPEN, [], False


def ledger_names_card(card_id) -> bool:
    """True when the outward-action ledger holds a row for this card (any state), or when the ledger cannot be read:
    not certain, so the card is opened. The ledger is the truth; the card's evidence.action is only its mirror."""
    try:
        import outward_ledger
        c = outward_ledger._conn()
        try:
            return c.execute("SELECT 1 FROM outward_actions WHERE card_id=? LIMIT 1", [str(card_id)]).fetchone() is not None
        finally:
            c.close()
    except Exception:  # noqa: BLE001
        return True


def banner_category(row: dict) -> tuple[str, list[dict], bool]:
    """card_category, and card.open for a card the outward ledger names (its mirror on the row may have failed)."""
    got = card_category(row)
    if got[0] != CATEGORY_OPEN and ledger_names_card(row.get("id")):
        return CATEGORY_OPEN, [], False
    return got


def card_from_approval(row: dict) -> dict:
    kind = "human_task" if row.get("kind") == "human_task" else "decision"
    agent = str(row.get("from_agent") or "")
    category, options, words = banner_category(row)
    body = str(row.get("question") or "")
    if row.get("kind") == "secret_form":     # the banner has no card around it: same text as approval_notify.push_text
        body = f"Secure form: {body}"
    return {"id": row["id"], "kind": kind, "agent": agent, "title": agent, "body": body,
            "category": category, "options": options, "free_text": words}


def card_from_voice_receipt(row: dict) -> dict:
    """The receipt push for a card answered by voice: "Friday answered" / "<question>: <what was picked>". Sent with the
    card's own id as collapse id (send_card), so on the device it replaces that card's banner, now answered."""
    picked = str(row.get("answer") or "")
    try:
        _, options, _ = card_category({**row, "status": "pending"})
        picked = next((o["label"] for o in options if str(o.get("n")) == str(row.get("option_n"))), picked)
    except Exception:  # noqa: BLE001 — the receipt still says what was answered, by verb
        pass
    if row.get("answer_text"):
        picked = f"{picked} ({row['answer_text']})" if picked else str(row["answer_text"])
    return {"id": row["id"], "kind": "voice_receipt", "agent": str(row.get("from_agent") or ""),
            "title": "Friday answered", "body": f"{row.get('question') or ''}: {picked}".strip(": "),
            "category": CATEGORY_VOICE_RECEIPT, "options": [], "free_text": False}


def card_from_questionnaire(row: dict) -> dict:
    agent = str(row.get("from_agent") or "")
    n = row.get("question_count")
    body = f"{row.get('title') or 'Questionnaire'}" + (f" ({n} questions)" if n else "")
    return {"id": row["id"], "kind": "questionnaire", "agent": agent, "title": agent, "body": body,
            "category": CATEGORY_OPEN}


def card_from_permission(row: dict) -> dict:
    """A live permission prompt (the gateway's perm: pseudo-row). It only opens the card: /approval-answers refuses a
    perm: id, so it never carries buttons. Title = the seat and the first line of the prompt."""
    agent = str(row.get("from_agent") or row.get("session") or "")
    ctx = str((row.get("menu") or {}).get("context") or "")
    first = next((s for s in (ln.strip(" \t│|") for ln in ctx.splitlines()) if s), "")
    return {"id": row["id"], "kind": "permission", "agent": agent, "title": f"{agent}: {first}" if first else agent,
            "body": str(row.get("question") or ""), "category": CATEGORY_OPEN}


def choose_targets(tokens: list[dict]) -> list[dict]:
    """Every registered phone, iPad, Mac and watch, phones first. The watch gets its own alert: a phone's alert reaches
    the wrist only while the phone is locked, so leaving the watch out whenever a phone was live kept it silent all
    the time the phone was in use."""
    phones = [t for t in tokens if t.get("platform") in PHONE_PLATFORMS]
    macs = [t for t in tokens if t.get("platform") == "mac"]
    watches = [t for t in tokens if t.get("platform") == "watch"]
    return phones + macs + watches


def _reason(text: str) -> str:
    try:
        got = json.loads(text or "{}").get("reason")
    except (ValueError, AttributeError):
        got = None
    return str(got) if got else ""


def _post_one(post, provider, tok: dict, body: str, collapse_id: str):
    host = HOSTS.get(str(tok.get("env") or "").lower(), HOSTS["production"])
    path = f"/3/device/{tok['token']}"
    for attempt in (0, 1):
        headers = {"authorization": f"bearer {provider.get()}", "apns-topic": tok["bundle_id"],
                   "apns-push-type": "alert", "apns-priority": "10", "apns-collapse-id": collapse_id[:64],
                   "apns-expiration": str(int(time.time()) + 24 * 3600)}
        status, text = post(host, path, headers, body)
        reason = _reason(text)
        # Only an EXPIRED token is renewed. Apple refuses a new token more often than every 20 minutes
        # (429 TooManyProviderTokenUpdates), so re-minting on InvalidProviderToken (a wrong key or team) or on
        # the rate limit itself would only make the next push fail too.
        if status == 403 and reason == "ExpiredProviderToken" and attempt == 0:
            provider.invalidate()
            continue
        return status, reason
    return status, reason


def send_payload(payload: dict, collapse_id: str, targets: list[dict], *, provider, post, unregister) -> dict:
    """Send one payload to each target. 410 Unregistered removes the token (APNs is the authority on a gone install);
    every other refusal keeps it. Never raises for one token; results carry fingerprints, not tokens."""
    body = payload_body(payload)
    out = {"sent": 0, "failed": 0, "results": []}
    for tok in targets:
        row = {"fp": fingerprint(tok.get("token", "")), "platform": tok.get("platform"), "env": tok.get("env")}
        try:
            status, reason = _post_one(post, provider, tok, body, collapse_id)
        except Exception as e:  # noqa: BLE001 — one token's failure never stops the rest
            status, reason = 0, type(e).__name__
        row.update(status=status, reason=reason)
        if status == 200:
            out["sent"] += 1
        else:
            out["failed"] += 1
            if status == 410:
                try:
                    unregister(tok["token"])
                    row["unregistered"] = True
                except Exception:  # noqa: BLE001
                    pass
        out["results"].append(row)
    return out


def sent_shape(card: dict, payload: dict) -> dict:
    """What a card's push carried, for the log (gm 12-03: a push that showed only Open could not be traced): the aps
    category, the option-button count, whether it took own words, and `fallback` when the payload had to drop the
    card's buttons for size (card_payload's card.open fallback); None otherwise."""
    sent = payload["aps"].get("category")
    wanted = card.get("category") or CATEGORY_OPEN
    return {"category": sent, "options": len(payload.get("options") or []), "free_text": payload.get("free_text"),
            "fallback": "payload_too_large" if sent != wanted else None}


def send_card(card: dict, targets: list[dict], *, provider, post, unregister) -> dict:
    payload = card_payload(card)
    got = send_payload(payload, card["id"], targets, provider=provider, post=post, unregister=unregister)
    got.update(sent_shape(card, payload))
    return got


class BurstCap:
    """At most `limit` card alerts per `window_s`; past it, ONE summary push (with a sound), then quiet updates of it,
    until the window moves on. `overflow` counts the cards the summary stands for."""

    def __init__(self, limit: int = 3, window_s: float = 60.0):
        self.limit, self.window_s = limit, window_s
        self._sent: list[float] = []
        self.overflow = 0

    def decide(self, now: float | None = None) -> str:
        now = time.time() if now is None else now
        self._sent = [t for t in self._sent if now - t < self.window_s]
        if not self._sent:
            self.overflow = 0
        if len(self._sent) < self.limit and not self.overflow:
            self._sent.append(now)
            return "alert"
        self.overflow += 1
        return "summary" if self.overflow == 1 else "summary_quiet"

    def summary_failed(self) -> None:
        """The summary reached no device: the next one is the first (it sounds and counts from here)."""
        self.overflow = 0


class Http2Post:
    """The real transport: one HTTP/2 client per host, kept open between pushes."""

    def __init__(self, timeout: float = 10.0):
        self._clients: dict = {}
        self._timeout = timeout

    def __call__(self, host, path, headers, body):
        import httpx
        c = self._clients.get(host)
        if c is None:
            c = self._clients[host] = httpx.Client(http2=True, base_url=f"https://{host}", timeout=self._timeout)
        r = c.post(path, headers=headers, content=body.encode() if isinstance(body, str) else body)
        return r.status_code, r.text

    def close(self):
        for c in self._clients.values():
            try:
                c.close()
            except Exception:  # noqa: BLE001
                pass
        self._clients.clear()
