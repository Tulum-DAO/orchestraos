"""apns_sender: direct APNs delivery for cards, against a fake APNs. No network, no real key: a throwaway
EC key is generated per test when `cryptography` is installed (the signing tests skip without it), and every
HTTP/2 post goes to a recorder that answers like APNs does."""
import base64
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import apns_sender as A


@pytest.fixture(autouse=True)
def _ledger(tmp_path, monkeypatch):
    """banner_category asks the outward ledger: a scratch one (an unreadable ledger opens every card)."""
    monkeypatch.setenv("OUTWARD_LEDGER_PATH", str(tmp_path / "outward-actions.db"))


def _tok(n):
    return f"{n:x}".rjust(64, "a")


PHONE = {"token": _tok(1), "platform": "iphone", "bundle_id": "org.example.app", "env": "sandbox"}
IPAD = {"token": _tok(2), "platform": "ipad", "bundle_id": "org.example.app", "env": "production"}
WATCH = {"token": _tok(3), "platform": "watch", "bundle_id": "org.example.app.watchkitapp", "env": "sandbox"}

CARD = {"id": "apr_0001", "kind": "decision", "agent": "builder", "title": "builder", "body": "Merge PR #12?"}


class FakeApns:
    """Records every post; answers each token from `replies` (status, reason) or 200."""
    def __init__(self, replies=None):
        self.posts, self.replies = [], dict(replies or {})

    def __call__(self, host, path, headers, body):
        self.posts.append({"host": host, "path": path, "headers": dict(headers), "body": json.loads(body)})
        tok = path.rsplit("/", 1)[-1]
        r = self.replies.get(tok, (200, ""))
        if isinstance(r, list):
            r = r.pop(0) if len(r) > 1 else r[0]
        status, reason = r
        return status, (json.dumps({"reason": reason}) if reason else "")


class FixedToken:
    def __init__(self):
        self.n, self.dropped = 0, 0

    def get(self):
        self.n += 1
        return f"jwt-{self.dropped}"

    def invalidate(self):
        self.dropped += 1


def _send(targets, fake, removed=None, card=CARD):
    removed = removed if removed is not None else []
    return A.send_card(card, targets, provider=FixedToken(), post=fake, unregister=removed.append), removed


# ---------------- config: by reference, env over the file, never a default key ----------------
def test_config_reads_push_section_and_env_wins():
    raw = {"push": {"delivery": "direct", "key_path": "/k/AuthKey.p8", "key_id": "KEY1234567", "team_id": "TEAM123456"}}
    cfg = A.load_config(raw, env={})
    assert (cfg.delivery, cfg.key_path, cfg.key_id, cfg.team_id) == ("direct", "/k/AuthKey.p8", "KEY1234567", "TEAM123456")
    cfg = A.load_config(raw, env={"ORCHESTRA_PUSH_DELIVERY": "none", "ORCHESTRA_APNS_KEY_ID": "OTHER12345"})
    assert cfg.delivery == "none" and cfg.key_id == "OTHER12345"


def test_config_unknown_delivery_is_none_and_nothing_is_assumed():
    assert A.load_config({"push": {"delivery": "apns"}}, env={}).delivery == "none"
    cfg = A.load_config({}, env={})
    assert (cfg.delivery, cfg.key_path, cfg.key_id, cfg.team_id) == ("none", "", "", "")


def test_config_ready_names_what_is_missing(tmp_path):
    key = tmp_path / "k.p8"
    cfg = A.PushConfig("direct", str(key), "KEY1234567", "TEAM123456")
    assert cfg.problem() == "key_unreadable"
    key.write_text("x")
    key.chmod(0o644)
    assert cfg.problem() == "key_mode"                  # a world-readable key is refused, as the gateway's own secrets
    key.chmod(0o600)
    assert cfg.problem() is None
    assert A.PushConfig("direct", str(key), "", "TEAM123456").problem() == "key_id_missing"
    assert A.PushConfig("direct", str(key), "KEY1234567", "").problem() == "team_id_missing"
    assert A.PushConfig("none", str(key), "KEY1234567", "TEAM123456").problem() == "delivery_not_direct"


# ---------------- the provider token: ES256, cached, renewed on demand ----------------
def _ec_key(tmp_path):
    ec = pytest.importorskip("cryptography.hazmat.primitives.asymmetric.ec")
    ser = pytest.importorskip("cryptography.hazmat.primitives.serialization")
    k = ec.generate_private_key(ec.SECP256R1())
    pem = k.private_bytes(ser.Encoding.PEM, ser.PrivateFormat.PKCS8, ser.NoEncryption())
    p = tmp_path / "AuthKey.p8"
    p.write_bytes(pem)
    p.chmod(0o600)
    return k, p


def _b64d(s):
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def test_provider_token_is_a_verifiable_es256_jwt(tmp_path):
    k, p = _ec_key(tmp_path)
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature
    cfg = A.PushConfig("direct", str(p), "KEY1234567", "TEAM123456")
    jwt = A.ProviderToken(cfg, clock=lambda: 1_800_000_000).get()
    h, c, s = jwt.split(".")
    assert json.loads(_b64d(h)) == {"alg": "ES256", "kid": "KEY1234567"}
    assert json.loads(_b64d(c)) == {"iss": "TEAM123456", "iat": 1_800_000_000}
    raw = _b64d(s)
    assert len(raw) == 64                                # JOSE r||s, not DER
    der = encode_dss_signature(int.from_bytes(raw[:32], "big"), int.from_bytes(raw[32:], "big"))
    k.public_key().verify(der, f"{h}.{c}".encode(), ec.ECDSA(hashes.SHA256()))


def test_provider_token_is_reused_under_50_minutes_and_renewed_after(tmp_path):
    _k, p = _ec_key(tmp_path)
    now = [1_800_000_000]
    t = A.ProviderToken(A.PushConfig("direct", str(p), "KEY1234567", "TEAM123456"), clock=lambda: now[0])
    first = t.get()
    now[0] += 49 * 60
    assert t.get() == first                              # Apple refuses a new token more often than every 20 min
    now[0] += 2 * 60
    assert t.get() != first
    again = t.get()
    t.invalidate()
    assert t.get() != again                              # a 403 ExpiredProviderToken asks for a fresh one


# ---------------- the payload: a deep link, never an answer credential ----------------
def test_provider_token_is_minted_once_under_concurrent_sends(tmp_path, monkeypatch):
    """Two sends at the moment the token expires must not both mint (Apple: 429 TooManyProviderTokenUpdates)."""
    import threading
    _k, p = _ec_key(tmp_path)
    mints = []
    real = A._es256_jwt

    def slow(*a):
        mints.append(1)
        threading.Event().wait(0.05)
        return real(*a)
    monkeypatch.setattr(A, "_es256_jwt", slow)
    t = A.ProviderToken(A.PushConfig("direct", str(p), "KEY1234567", "TEAM123456"))
    ths = [threading.Thread(target=t.get) for _ in range(4)]
    [x.start() for x in ths]
    [x.join() for x in ths]
    assert len(mints) == 1


def test_payload_names_the_card_and_deep_links_to_it():
    body = A.card_payload(CARD)
    assert body["aps"]["alert"] == {"title": "builder", "body": "Merge PR #12?"}
    assert body["aps"]["category"] == "card.open"                # no category given: the banner only opens the card
    assert body["aps"]["thread-id"] == "builder"
    assert body["aps"]["sound"] == "default"
    assert body["card_id"] == "apr_0001" and body["kind"] == "decision"
    assert body["deep_link"] == "orchestra://card/apr_0001"
    flat = json.dumps(body).lower()
    assert "token" not in flat and "bearer" not in flat and "answer" not in flat


def test_payload_body_is_cut_to_fit_apns():
    body = A.card_payload({**CARD, "body": "x" * 10_000})
    assert len(json.dumps(body).encode()) < 4096
    assert body["aps"]["alert"]["body"].endswith("…")


def test_card_from_rows():
    row = {"id": "apr_1", "from_agent": "gm", "question": "Ship it?", "kind": "menu"}
    assert A.card_from_approval(row) == {"id": "apr_1", "kind": "decision", "agent": "gm", "title": "gm", "body": "Ship it?",
                                         "category": "card.open", "options": [], "free_text": False}
    assert A.card_from_approval({**row, "kind": "human_task"})["kind"] == "human_task"
    q = {"id": "qnr_1", "from_agent": "pm", "title": "Launch plan", "question_count": 3}
    assert A.card_from_questionnaire(q) == {"id": "qnr_1", "kind": "questionnaire", "agent": "pm", "title": "pm",
                                            "body": "Launch plan (3 questions)",
                                            "category": "card.open"}   # a form opens the app, no buttons


# ---------------- targets: every device the person registered ----------------
def test_phone_and_watch_are_both_alerted():
    # The watch gets its own alert: a phone's alert reaches the wrist only while the phone is locked, so a watch
    # left out whenever a phone token exists stayed silent all the time the phone was in use.
    assert A.choose_targets([PHONE, WATCH, IPAD]) == [PHONE, IPAD, WATCH]


def test_a_watch_alone_is_alerted():
    assert A.choose_targets([WATCH]) == [WATCH]
    assert A.choose_targets([]) == []


MAC = {"token": _tok(4), "platform": "mac", "bundle_id": "org.example.mac", "env": "sandbox"}


def test_every_platform_is_alerted_phones_first():
    assert A.choose_targets([WATCH, MAC, PHONE]) == [PHONE, MAC, WATCH]
    assert A.choose_targets([MAC, WATCH]) == [MAC, WATCH]


def test_an_unknown_platform_is_not_alerted():
    assert A.choose_targets([{**PHONE, "platform": "tv"}, WATCH]) == [WATCH]


# ---------------- sending ----------------
def test_each_token_goes_to_its_own_host_and_topic():
    fake = FakeApns()
    (res, _r) = _send([PHONE, IPAD], fake)
    assert res["sent"] == 2 and res["failed"] == 0
    by_tok = {p["path"].rsplit("/", 1)[-1]: p for p in fake.posts}
    assert by_tok[PHONE["token"]]["host"] == "api.sandbox.push.apple.com"
    assert by_tok[IPAD["token"]]["host"] == "api.push.apple.com"
    h = by_tok[PHONE["token"]]["headers"]
    assert h["apns-topic"] == "org.example.app"
    assert h["apns-push-type"] == "alert" and h["apns-priority"] == "10"
    assert h["apns-collapse-id"] == "apr_0001"
    assert h["authorization"] == "bearer jwt-0"


def test_410_unregisters_the_token_and_400_keeps_it():
    fake = FakeApns({PHONE["token"]: (410, "Unregistered"), IPAD["token"]: (400, "BadDeviceToken")})
    res, removed = _send([PHONE, IPAD], fake)
    assert res["sent"] == 0 and res["failed"] == 2
    assert removed == [PHONE["token"]]                   # APNs is the authority on a dead install; a 400 is not
    assert {r["reason"] for r in res["results"]} == {"Unregistered", "BadDeviceToken"}


def test_expired_provider_token_is_renewed_once_and_retried():
    fake = FakeApns({PHONE["token"]: [(403, "ExpiredProviderToken"), (200, "")]})
    res, _ = _send([PHONE], fake)
    assert res["sent"] == 1
    assert [p["headers"]["authorization"] for p in fake.posts] == ["bearer jwt-0", "bearer jwt-1"]


@pytest.mark.parametrize("reason", ["InvalidProviderToken", "TooManyProviderTokenUpdates"])
def test_a_refused_provider_token_is_not_reminted(reason):
    """Only an EXPIRED token is renewed: Apple refuses a new token more often than every 20 minutes, so re-minting on
    any other refusal (a wrong key, the rate limit itself) only makes the next push fail too."""
    fake = FakeApns({PHONE["token"]: (403 if reason == "InvalidProviderToken" else 429, reason)})
    provider = FixedToken()
    res = A.send_card(CARD, [PHONE], provider=provider, post=fake, unregister=lambda t: None)
    assert res["sent"] == 0 and len(fake.posts) == 1 and provider.dropped == 0


def test_a_post_that_raises_fails_that_token_only():
    calls = []

    def post(host, path, headers, body):
        calls.append(path)
        if len(calls) == 1:
            raise OSError("connection reset")
        return 200, ""
    res = A.send_card(CARD, [PHONE, IPAD], provider=FixedToken(), post=post, unregister=lambda t: None)
    assert res["sent"] == 1 and res["failed"] == 1


def test_results_never_carry_a_token():
    fake = FakeApns({PHONE["token"]: (400, "BadDeviceToken")})
    res, _ = _send([PHONE], fake)
    text = json.dumps(res)
    assert PHONE["token"] not in text and "jwt-" not in text
    assert res["results"][0]["fp"] == A.fingerprint(PHONE["token"])


# ---------------- bursts: a few alerts, then one summary ----------------
def test_burst_cap_alerts_then_summarises_quietly():
    cap = A.BurstCap(limit=3, window_s=60)
    got = [cap.decide(now=100 + i) for i in range(6)]
    assert got == ["alert", "alert", "alert", "summary", "summary_quiet", "summary_quiet"]
    assert cap.overflow == 3
    assert cap.decide(now=200) == "alert"                # the window moved on
    assert cap.overflow == 0


def test_summary_payload_replaces_itself_on_the_device():
    loud = A.summary_payload(1, quiet=False)
    quiet = A.summary_payload(4, quiet=True)
    assert loud["aps"]["alert"]["body"] == "1 more card is waiting"
    assert quiet["aps"]["alert"]["body"] == "4 more cards are waiting"
    assert "sound" in loud["aps"] and "sound" not in quiet["aps"]
    assert A.SUMMARY_COLLAPSE_ID == "orchestra-burst"


# ---------------- action categories: which buttons a banner offers ----------------
def _menu(options, **extra):
    return json.dumps({"question": "Ship it?", "options": options, **extra})


def _opt(n, label, kind="direct"):
    return {"n": str(n), "label": label, "input_kind": kind}


WRITE_IN = _opt(3, "Other / Write-in...", "free_text")
FILED = {"id": "apr_9", "from_agent": "builder", "question": "Ship it?", "kind": "menu", "origin": None,
         "options": json.dumps(["Ship", "Hold", "Other / Write-in..."]),
         "menu": _menu([_opt(1, "Ship"), _opt(2, "Hold"), WRITE_IN])}


def test_a_plain_approve_deny_card_gets_approve_and_deny():
    row = {"id": "apr_1", "kind": None, "options": json.dumps(["approve", "deny"])}
    assert A.card_category(row) == ("card.approve", [], False)
    assert A.card_category({**row, "options": json.dumps(["approve", "deny", "hold"])})[0] == "card.open"


def test_a_card_that_runs_something_outward_is_never_answered_from_a_banner():
    """Review #767: one tap on Approve moved an outward-ledger action to approved without the banner showing the action;
    a reply card's Send would sign a reply nobody read."""
    plain = {"id": "apr_1", "kind": None, "options": json.dumps(["approve", "deny"])}
    action = {**plain, "evidence": json.dumps({"action": {"hash": "h", "state": "asked"}})}
    assert A.card_category(action) == ("card.open", [], False)
    reply = {**FILED, "evidence": json.dumps({"send": {"text": "ok"}})}
    assert A.card_category(FILED)[0] == "card.options" and A.card_category(reply)[0] == "card.open"
    assert A.card_category({**plain, "evidence": "{not json"})[0] == "card.open"   # unreadable: not certain
    assert A.card_category({**plain, "evidence": json.dumps({"assist": 1})})[0] == "card.approve"


def test_the_ledger_decides_not_the_cards_mirror_of_it(monkeypatch):
    """Review #767 delta: evidence.action is a best-effort mirror; a ledger row whose mirror never landed must still
    keep the banner's buttons off, and a ledger that cannot be read opens the card."""
    import outward_ledger
    row = {"id": "apr_ledger_1", "kind": None, "options": json.dumps(["approve", "deny"]), "from_agent": "a",
           "question": "Send it?"}
    assert A.card_from_approval(row)["category"] == "card.approve"
    c = outward_ledger._conn()
    c.execute("INSERT INTO outward_actions (id, action_hash, action, material_args, card_id, run_on, actor, state, policy, "
              "attempt, created_at, updated_at) VALUES ('oa_1','h1','send_email','{}','apr_ledger_1','[\"approve\"]',"
              "'t','asked','once',1,'2026-12-01T00:00:00Z','2026-12-01T00:00:00Z')")
    c.close()
    assert A.card_category(row)[0] == "card.approve"                 # the row alone cannot tell
    assert A.card_from_approval(row)["category"] == "card.open"      # the ledger can
    monkeypatch.setattr(outward_ledger, "_conn", lambda: (_ for _ in ()).throw(OSError("locked")))
    assert A.card_from_approval({**row, "id": "apr_other"})["category"] == "card.open"


def test_a_task_for_you_gets_done_and_cant():
    assert A.card_category({"kind": "human_task", "options": json.dumps(["done", "cant", "snooze"])})[0] == "card.task"


def test_a_filed_card_with_two_to_four_options_gets_its_option_buttons_and_own_words():
    assert A.card_category(FILED) == ("card.options", [{"n": "1", "label": "Ship"}, {"n": "2", "label": "Hold"}], True)
    no_words = {**FILED, "menu": _menu([_opt(1, "Ship"), _opt(2, "Hold")])}
    assert A.card_category(no_words) == ("card.options", [{"n": "1", "label": "Ship"}, {"n": "2", "label": "Hold"}], False)
    four = {**FILED, "menu": _menu([_opt(i, f"o{i}") for i in range(1, 5)] + [_opt(5, "Other", "free_text")])}
    assert [o["n"] for o in A.card_category(four)[1]] == ["1", "2", "3", "4"]


def test_one_option_or_more_than_four_is_open_only():
    assert A.card_category({**FILED, "menu": _menu([_opt(1, "Ship"), WRITE_IN])})[0] == "card.open"
    five = {**FILED, "menu": _menu([_opt(i, f"o{i}") for i in range(1, 6)])}
    assert A.card_category(five)[0] == "card.open"


def test_a_card_that_only_takes_words_gets_the_words_button():
    assert A.card_category({**FILED, "menu": _menu([_opt(1, "Your answer", "free_text")])}) == ("card.words", [], True)


def test_screen_mirrors_gates_grants_and_odd_menus_only_open_the_card():
    assert A.card_category({**FILED, "origin": "menu_bridge"})[0] == "card.open"     # a menu on an agent's screen
    assert A.card_category({**FILED, "origin": "gate"})[0] == "card.open"            # a held tool call
    captured = {**FILED, "menu": _menu([_opt(1, "Ship"), _opt(2, "Hold")], checkbox=True)}
    assert A.card_category(captured)[0] == "card.open"                               # multi-select / captured fields
    chat = {**FILED, "menu": _menu([_opt(1, "Ship"), _opt(2, "Hold"), _opt(3, "Chat about this", "chat")])}
    assert A.card_category(chat)[0] == "card.open"
    for bad in ("not json", json.dumps([1, 2]), json.dumps({"question": "q", "options": [{"n": "", "label": "x"}]})):
        assert A.card_category({**FILED, "menu": bad})[0] == "card.open"
    assert A.card_category({"kind": "permission"})[0] == "card.open"


def test_the_payload_carries_buttons_only_where_the_category_uses_them():
    body = A.card_payload(A.card_from_approval(FILED))
    assert body["aps"]["category"] == "card.options"
    assert body["options"] == [{"n": "1", "label": "Ship"}, {"n": "2", "label": "Hold"}] and body["free_text"] is True
    task = A.card_payload(A.card_from_approval({"id": "apr_2", "kind": "human_task", "question": "Plug in"}))
    assert task["aps"]["category"] == "card.task" and "options" not in task and "free_text" not in task
    q = A.card_payload(A.card_from_questionnaire({"id": "qnr_1", "from_agent": "pm", "title": "Plan"}))
    assert q["aps"]["category"] == "card.open" and q["kind"] == "questionnaire"


def test_long_labels_still_fit_one_push():
    long = {**FILED, "menu": _menu([_opt(i, "x" * 5000) for i in range(1, 5)] + [WRITE_IN])}
    body = A.card_payload({**A.card_from_approval(long), "body": "y" * 10_000})
    assert len(json.dumps(body).encode()) < 4096
    assert all(o["label"].endswith("…") for o in body["options"])


def test_the_size_is_counted_in_the_bytes_actually_sent():
    """Review #767: the sender ASCII-escaped non-ASCII (6-12 bytes a character) while the cut counted characters, so
    four long Spanish/emoji labels pushed a card past 4 KB and it got no push at all."""
    wide = {**FILED, "menu": _menu([_opt(i, "ñ😀" * 150) for i in range(1, 5)] + [WRITE_IN])}
    body = A.card_payload({**A.card_from_approval(wide), "body": "é" * 900})
    assert A.payload_bytes(body) <= A.MAX_PAYLOAD_BYTES
    assert "\\u" not in A.payload_body(body)                                          # sent as UTF-8, not escaped
    small = A.card_payload({**A.card_from_approval({**FILED, "menu": _menu([_opt(1, "sí"), _opt(2, "no")])}), "body": "¿ok?"})
    assert small["aps"]["category"] == "card.options" and small["options"][0]["label"] == "sí"


def test_buttons_that_do_not_fit_are_dropped_before_the_push_is():
    wide = {**FILED, "menu": _menu([_opt(i, "😀" * 200) for i in range(1, 5)] + [WRITE_IN])}
    body = A.card_payload({**A.card_from_approval(wide), "body": "😀" * 1000})
    assert A.payload_bytes(body) <= A.MAX_PAYLOAD_BYTES
    assert body["aps"]["category"] == "card.open" and "options" not in body and "free_text" not in body
    assert body["aps"]["alert"]["body"]                                                # still says what it is
    posted = []
    A.send_payload(body, "c", [{"token": "t", "bundle_id": "b", "platform": "iphone"}],
                   provider=type("P", (), {"get": lambda self: "jwt", "invalidate": lambda self: None})(),
                   post=lambda host, path, headers, data: posted.append(data) or (200, ""), unregister=lambda t: None)
    assert posted == [A.payload_body(body)] and len(posted[0].encode("utf-8")) <= A.MAX_PAYLOAD_BYTES
    titled = A.card_payload({**A.card_from_approval(FILED), "title": "😀" * 1000, "body": "😀" * 1000})
    assert A.payload_bytes(titled) <= A.MAX_PAYLOAD_BYTES                                # a long title is shortened too


# ---------------- what a push carried is reported, so a log can prove it (gm msg_ae048a6e, 12-03) ----------------
OPTIONS_CARD = dict(CARD, category=A.CATEGORY_OPTIONS, free_text=True,
                    options=[{"n": "1", "label": "Ship"}, {"n": "2", "label": "Hold"}, {"n": "3", "label": "Later"}])


def test_send_card_reports_the_category_buttons_and_words_it_sent():
    res, _ = _send([PHONE], FakeApns(), card=OPTIONS_CARD)
    assert (res["category"], res["options"], res["free_text"], res["fallback"]) == ("card.options", 3, True, None)
    plain, _ = _send([PHONE], FakeApns())
    assert (plain["category"], plain["options"], plain["fallback"]) == ("card.open", 0, None)


def test_a_card_whose_buttons_did_not_fit_reports_the_fallback(monkeypatch):
    monkeypatch.setattr(A, "MAX_PAYLOAD_BYTES", 300)
    fake = FakeApns()
    res, _ = _send([PHONE], fake, card=dict(OPTIONS_CARD, body="x" * 200))
    assert fake.posts[0]["body"]["aps"]["category"] == "card.open"
    assert (res["category"], res["options"], res["fallback"]) == ("card.open", 0, "payload_too_large")


# ---------------- the numbered options close a card.options alert body (gm msg_6c165f4f, 12-03) ----------------
def test_a_card_options_alert_body_ends_with_its_numbered_options():
    p = A.card_payload(dict(OPTIONS_CARD, body="Ship the release?"))
    assert p["aps"]["alert"]["body"] == "Ship the release?\n1 Ship - 2 Hold - 3 Later"
    assert A.options_line(p["options"]) == "1 Ship - 2 Hold - 3 Later"
    assert A.card_payload(CARD)["aps"]["alert"]["body"] == "Merge PR #12?"            # other categories unchanged


def test_options_that_do_not_fit_take_their_line_with_them(monkeypatch):
    monkeypatch.setattr(A, "MAX_PAYLOAD_BYTES", 300)
    p = A.card_payload(dict(OPTIONS_CARD, body="x" * 200))
    assert p["aps"]["category"] == "card.open" and "1 Ship" not in p["aps"]["alert"]["body"]
    assert A.payload_bytes(p) <= 300


def test_the_options_line_goes_before_the_buttons_do(monkeypatch):
    # grok first pass #816 (msg_f2e7fa8e): the line alone must never cost a card the buttons that fit without it
    card = dict(OPTIONS_CARD, body="x" * 200)
    monkeypatch.setattr(A, "MAX_PAYLOAD_BYTES", 10 ** 6)
    with_line = A.card_payload(card)
    without_line = dict(with_line, aps=dict(with_line["aps"], alert=dict(with_line["aps"]["alert"], body="x" * 200)))
    monkeypatch.setattr(A, "MAX_PAYLOAD_BYTES", A.payload_bytes(without_line))
    p = A.card_payload(card)
    assert p["aps"]["category"] == "card.options" and len(p["options"]) == 3 and p["free_text"] is True
    assert p["aps"]["alert"]["body"] == "x" * 200 and A.payload_bytes(p) <= A.MAX_PAYLOAD_BYTES
