"""POST /push/send: the gateway's APNs sender for one pending card, against a fake APNs, and approval_notify's use
of it. Hermetic: a temp data dir, a temp ledger, a throwaway key file; nothing is sent and no live state is read."""
import asyncio
import json
import os

import pytest

import scripts.watch_gateway as G
import scripts.apns_sender as A
from scripts.approval_schema import ApprovalStore
from scripts.questionnaire_schema import QuestionnaireStore

FLEET_BEARER = "fleet-token-value"
FLEET = {"id": "legacy", "label": "legacy-fleet-token", "scopes": ["*"]}
PHONE = {"token": "ab" * 32, "platform": "iphone", "bundle_id": "co.bizypro.OrchestraOS", "env": "sandbox", "rev": 1}
WATCH = {"token": "cd" * 32, "platform": "watch", "bundle_id": "co.bizypro.OrchestraOS.watchkitapp", "env": "sandbox",
         "rev": 1}


class _Req(dict):
    def __init__(self, payload, principal=FLEET):
        super().__init__()
        self["principal"] = principal
        self.headers = {}
        self._payload = payload

    async def json(self):
        return self._payload


class FakeApns:
    def __init__(self, status=200, reason=""):
        self.posts, self.status, self.reason = [], status, reason

    def __call__(self, host, path, headers, body):
        self.posts.append({"host": host, "path": path, "headers": dict(headers), "body": json.loads(body)})
        return self.status, (json.dumps({"reason": self.reason}) if self.reason else "")


class FixedToken:
    def get(self):
        return "jwt"

    def invalidate(self):
        pass


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("ORCHESTRA_DIR", str(tmp_path))
    monkeypatch.setenv("ORCHESTRA_CONFIG", str(tmp_path / "none.toml"))
    key = tmp_path / "AuthKey.p8"
    key.write_text("not read in these tests")
    key.chmod(0o600)
    for k, v in {"ORCHESTRA_PUSH_DELIVERY": "direct", "ORCHESTRA_APNS_KEY_PATH": str(key),
                 "ORCHESTRA_APNS_KEY_ID": "KEY1234567", "ORCHESTRA_APNS_TEAM_ID": "TEAM123456"}.items():
        monkeypatch.setenv(k, v)
    monkeypatch.delenv("ORCHESTRA_PUSH_BUNDLE_IDS", raising=False)
    monkeypatch.setattr(G, "gateway_token", lambda: FLEET_BEARER)
    # answer_surface/answered_by ride a DDL gate; this host arms it by a ~/runtime sentinel, CI has none (#767 CI red)
    monkeypatch.setenv("APPROVAL_DDL_ARMED", "m20260825_answer_attribution")
    ledger = ApprovalStore(db_path=str(tmp_path / "ledger.db")); ledger.migrate()
    qstore = QuestionnaireStore(db_path=str(tmp_path / "ledger.db")); qstore.migrate()
    monkeypatch.setattr(G, "ApprovalStore", lambda *a, **k: ledger)
    monkeypatch.setattr(G, "QuestionnaireStore", lambda *a, **k: qstore)
    fake = FakeApns()
    G._apns_reset(provider=FixedToken(), post=fake)
    yield type("Env", (), {"ledger": ledger, "qstore": qstore, "fake": fake, "dir": tmp_path})
    G._apns_reset()


def _register(*toks):
    store = G._push_store()
    for t in toks:
        assert store.register(G._legacy_push_principal(), dict(t), G._push_owner_state) is None


def _card(ledger, q="Merge PR #12?", agent="builder"):
    return ledger.create(from_agent=agent, question=q, worker_kind="pane", options=["approve", "deny"])


def _send(payload, principal=FLEET):
    r = asyncio.run(G.handle_push_send(_Req(payload, principal)))
    return r.status, json.loads(r.body)


def test_a_pending_card_reaches_the_phone_and_the_watch_each_on_its_own_topic(env):
    _register(PHONE, WATCH)
    rid = _card(env.ledger)
    status, body = _send({"card_id": rid})
    assert status == 200 and body["ok"] and body["sent"] == 2
    assert [p["headers"]["apns-topic"] for p in env.fake.posts] == ["co.bizypro.OrchestraOS",
                                                                     "co.bizypro.OrchestraOS.watchkitapp"]
    for post in env.fake.posts:
        assert post["host"] == "api.sandbox.push.apple.com"
        assert post["body"]["card_id"] == rid and post["body"]["aps"]["alert"]["body"] == "Merge PR #12?"
    assert PHONE["token"] not in json.dumps(body) and WATCH["token"] not in json.dumps(body)


def test_a_questionnaire_is_sent_as_one(env):
    _register(PHONE)
    qid = env.qstore.create("pm", "Launch plan", [{"prompt": "When?", "kind": "free_text"}])
    status, body = _send({"qnr_id": qid})
    assert status == 200 and body["sent"] == 1
    assert env.fake.posts[0]["body"]["aps"]["category"] == "card.open"        # a questionnaire opens; no banner buttons


def test_not_direct_or_not_ready_is_refused_and_sends_nothing(env, monkeypatch):
    _register(PHONE)
    rid = _card(env.ledger)
    monkeypatch.setenv("ORCHESTRA_PUSH_DELIVERY", "none")
    status, body = _send({"card_id": rid})
    assert status == 409 and body["reason"] == "delivery_not_direct"
    monkeypatch.setenv("ORCHESTRA_PUSH_DELIVERY", "direct")
    monkeypatch.setenv("ORCHESTRA_APNS_TEAM_ID", "")
    status, body = _send({"card_id": rid})
    assert status == 409 and body["reason"] == "team_id_missing"
    assert env.fake.posts == []


def test_an_answered_or_unknown_card_is_not_pushed(env):
    _register(PHONE)
    rid = _card(env.ledger)
    env.ledger.record_answer(rid, "approve", None)
    assert _send({"card_id": rid}) == (409, {"ok": False, "reason": "not_pending"})
    assert _send({"card_id": "apr_nope"}) == (409, {"ok": False, "reason": "not_pending"})
    assert _send({})[0] == 400
    assert env.fake.posts == []


def test_no_registered_device_is_sent_zero_not_an_error(env):
    rid = _card(env.ledger)
    status, body = _send({"card_id": rid})
    assert status == 200 and body == {"ok": True, "sent": 0, "failed": 0, "reason": "no_tokens", "results": []}


def test_410_drops_the_token_from_the_store(env):
    _register(PHONE)
    env.fake.status, env.fake.reason = 410, "Unregistered"
    status, body = _send({"card_id": _card(env.ledger)})
    assert body["sent"] == 0 and body["failed"] == 1
    assert G.push_targets() == []


def test_a_burst_becomes_three_alerts_then_one_summary(env):
    _register(PHONE)
    got = [_send({"card_id": _card(env.ledger, q=f"card {i}")})[1] for i in range(5)]
    assert [b.get("coalesced", False) for b in got] == [False, False, False, True, True]
    assert all(b["sent"] == 1 for b in got)
    bodies = [p["body"] for p in env.fake.posts]
    assert len(bodies) == 5
    assert all("card_id" in b for b in bodies[:3]) and not any("card_id" in b for b in bodies[3:])
    assert bodies[3]["aps"]["alert"]["body"] == "1 more card is waiting" and "sound" in bodies[3]["aps"]
    assert bodies[4]["aps"]["alert"]["body"] == "2 more cards are waiting" and "sound" not in bodies[4]["aps"]
    assert env.fake.posts[4]["headers"]["apns-collapse-id"] == A.SUMMARY_COLLAPSE_ID


def test_a_failed_summary_is_not_coalesced_and_the_next_one_sounds(env):
    """orchestra-builder BLOCK at a68cd3e5: a burst summary that reached no device must not count as the card's
    push (it would be stamped notified and ntfy skipped), and the next summary must sound, not update a summary
    that never arrived."""
    _register(PHONE)
    for i in range(3):
        assert _send({"card_id": _card(env.ledger, q=f"card {i}")})[1]["sent"] == 1
    env.fake.status = 500
    status, body = _send({"card_id": _card(env.ledger, q="card 3")})
    assert body["sent"] == 0 and not body.get("coalesced")
    env.fake.status = 200
    status, body = _send({"card_id": _card(env.ledger, q="card 4")})
    assert body["sent"] == 1 and body["coalesced"]
    last = env.fake.posts[-1]["body"]["aps"]
    assert last["alert"]["body"] == "1 more card is waiting" and "sound" in last


def test_a_read_only_device_cannot_trigger_a_push():
    assert G.ROUTE_SCOPES[("POST", "/push/send")] == "message"


def test_capabilities_and_registration_read_the_config_file(env, monkeypatch, tmp_path):
    monkeypatch.delenv("ORCHESTRA_PUSH_DELIVERY", raising=False)
    cfg = tmp_path / "orchestra.toml"
    cfg.write_text('[push]\ndelivery = "direct"\n')
    monkeypatch.setenv("ORCHESTRA_CONFIG", str(cfg))
    assert G._push_delivery() == "direct"                    # a seat shell's approval.py reads the same file
    cfg.write_text('[push]\ndelivery = "carrier-pigeon"\n')
    assert G._push_delivery() == "none"


# ---------------- approval_notify: direct first, ntfy untouched otherwise ----------------
import scripts.approval_notify as N


class _Resp:
    def __init__(self, body):
        self._b = json.dumps(body).encode()

    def read(self):
        return self._b

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _notify_env(monkeypatch, tmp_path, answer):
    ledger = ApprovalStore(db_path=str(tmp_path / "n.db")); ledger.migrate()
    calls, ntfy = [], []
    monkeypatch.setattr(N, "_policy_gate", lambda kind, row, store: N.notify_policy.OK)
    monkeypatch.setattr(N, "ntfy_token", lambda: "ntfy-tok")
    monkeypatch.setattr(N, "_http_post", lambda url, headers, data: ntfy.append(json.loads(data)) or 200)

    def urlopen(req, timeout=None):
        calls.append({"url": req.full_url, "body": json.loads(req.data), "auth": req.headers.get("Authorization")})
        if isinstance(answer, Exception):
            raise answer
        return _Resp(answer)
    monkeypatch.setattr(N.urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(N, "_gateway", lambda: ("http://127.0.0.1:9", "gw-bearer"))
    return ledger, calls, ntfy


def test_direct_delivery_stamps_on_a_sent_push_and_skips_ntfy(env, monkeypatch, tmp_path):
    ledger, calls, ntfy = _notify_env(monkeypatch, tmp_path, {"ok": True, "sent": 1})
    rid = _card(ledger)
    N.notify(rid, store=ledger)
    assert calls == [{"url": "http://127.0.0.1:9/push/send", "body": {"card_id": rid}, "auth": "Bearer gw-bearer"}]
    assert ntfy == [] and ledger.get(rid)["notified_at"]


def test_a_coalesced_card_counts_as_notified(env, monkeypatch, tmp_path):
    ledger, calls, ntfy = _notify_env(monkeypatch, tmp_path, {"ok": True, "sent": 1, "coalesced": True})
    rid = _card(ledger)
    N.notify(rid, store=ledger)
    assert ntfy == [] and ledger.get(rid)["notified_at"]


@pytest.mark.parametrize("answer", [{"ok": True, "sent": 0, "reason": "no_tokens"}, OSError("gateway down"),
                                    {"ok": False, "reason": "key_unreadable"},
                                    {"ok": True, "sent": 0, "failed": 1, "coalesced": True}])
def test_nothing_sent_falls_back_to_ntfy_as_today(env, monkeypatch, tmp_path, answer):
    ledger, calls, ntfy = _notify_env(monkeypatch, tmp_path, answer)
    rid = _card(ledger)
    N.notify(rid, store=ledger)
    assert len(calls) == 1 and len(ntfy) == 1 and ledger.get(rid)["notified_at"]


def test_not_direct_never_asks_the_gateway(env, monkeypatch, tmp_path):
    monkeypatch.setenv("ORCHESTRA_PUSH_DELIVERY", "none")
    ledger, calls, ntfy = _notify_env(monkeypatch, tmp_path, {"ok": True, "sent": 1})
    rid = _card(ledger)
    N.notify(rid, store=ledger)
    assert calls == [] and len(ntfy) == 1


def test_questionnaire_direct_delivery(env, monkeypatch, tmp_path):
    _l, calls, ntfy = _notify_env(monkeypatch, tmp_path, {"ok": True, "sent": 1})
    qstore = QuestionnaireStore(db_path=str(tmp_path / "q.db")); qstore.migrate()
    qid = qstore.create("pm", "Launch plan", [{"prompt": "When?", "kind": "free_text"}])
    N.notify_questionnaire(qid, store=qstore)
    assert calls[0]["body"] == {"qnr_id": qid} and ntfy == [] and qstore.get(qid)["notified_at"]


def _apns_claim(field, rid):
    L = N._ledger()
    return L.claim_direct("notify.apns", {"card_id": rid}, actor="other-notifier", policy="at_least_once")


def test_a_push_already_in_flight_is_never_doubled_by_ntfy(env, monkeypatch, tmp_path):
    """codex BLOCK at 1e6942d3: a second notify (the cron backstop overlapping the inline one) found the APNs claim
    executing and fell through to ntfy, so the card could buzz twice. It now leaves the card to the push in flight."""
    ledger, calls, ntfy = _notify_env(monkeypatch, tmp_path, {"ok": True, "sent": 1})
    rid = _card(ledger)
    _apns_claim("card_id", rid)                       # another process is pushing this card right now
    N.notify(rid, store=ledger)
    assert calls == [] and ntfy == []
    assert not ledger.get(rid)["notified_at"]         # the process in flight stamps it (or falls back itself)


def test_a_questionnaire_push_in_flight_is_never_doubled(env, monkeypatch, tmp_path):
    _l, calls, ntfy = _notify_env(monkeypatch, tmp_path, {"ok": True, "sent": 1})
    qstore = QuestionnaireStore(db_path=str(tmp_path / "q.db")); qstore.migrate()
    qid = qstore.create("pm", "Launch plan", [{"prompt": "When?", "kind": "free_text"}])
    _apns_claim("qnr_id", qid)
    N.notify_questionnaire(qid, store=qstore)
    assert calls == [] and ntfy == []


def test_a_push_whose_resend_is_spent_still_falls_back_to_ntfy(env, monkeypatch, tmp_path):
    """Twice uncertain (the network call may or may not have reached Apple, both times): the ledger refuses a third
    APNs try, and the card still gets its ntfy push rather than none."""
    ledger, calls, ntfy = _notify_env(monkeypatch, tmp_path, {"ok": True, "sent": 1})
    # The second uncertain files the ledger's own card (and pushes it through a fresh notify): not under test here,
    # and it must not reach for the install's gateway token.
    monkeypatch.setattr(N._ledger(), "_file_uncertain_card", lambda row: None)
    rid = _card(ledger)
    for _ in range(2):
        c = _apns_claim("card_id", rid)
        N._ledger().finish(c["action_hash"], "uncertain", "timeout during send")
    N.notify(rid, store=ledger)
    assert calls == [] and len(ntfy) == 1 and ledger.get(rid)["notified_at"]


def test_a_dead_notifiers_claim_does_not_leave_the_card_without_a_push(env, monkeypatch, tmp_path):
    """Review of #737: STOP trusts the holder is alive. A notifier killed mid-send (a gateway restart) left an
    executing claim and every backstop beat stopped. The claim is swept to uncertain and its one resend goes out."""
    import socket
    ledger, calls, ntfy = _notify_env(monkeypatch, tmp_path, {"ok": True, "sent": 1})
    rid = _card(ledger)
    N._ledger().claim_direct("notify.apns", {"card_id": rid}, actor="dead-notifier", policy="at_least_once",
                             pid=4194000, pid_start="1", host=socket.gethostname())
    N.notify(rid, store=ledger)
    assert len(calls) == 1 and ntfy == [] and ledger.get(rid)["notified_at"]


# ---------------- notification action buttons ----------------
def test_a_filed_card_with_options_pushes_its_buttons(env):
    _register(PHONE, WATCH)
    rid = env.ledger.create(from_agent="builder", question="Ship it?", worker_kind="pane", kind="menu",
                            options=["Ship", "Hold", "Other / Write-in..."],
                            menu={"question": "Ship it?", "options": [
                                {"n": "1", "label": "Ship", "input_kind": "direct"},
                                {"n": "2", "label": "Hold", "input_kind": "direct"},
                                {"n": "3", "label": "Other / Write-in...", "input_kind": "free_text"}]})
    status, body = _send({"card_id": rid})
    assert status == 200 and body["sent"] == 2
    for post in env.fake.posts:                                  # the same buttons on the phone and the watch
        assert post["body"]["aps"]["category"] == "card.options"
        assert post["body"]["options"] == [{"n": "1", "label": "Ship"}, {"n": "2", "label": "Hold"}]
        assert post["body"]["free_text"] is True


def test_the_push_send_line_logs_the_category_and_buttons_sent(env, caplog):
    """gm 12-03: pushes showed only Open and the server log could not say what was sent."""
    _register(PHONE)
    rid = env.ledger.create(from_agent="builder", question="Ship it?", worker_kind="pane", kind="menu",
                            options=["Ship", "Hold", "Other / Write-in..."],
                            menu={"question": "Ship it?", "options": [
                                {"n": "1", "label": "Ship", "input_kind": "direct"},
                                {"n": "2", "label": "Hold", "input_kind": "direct"},
                                {"n": "3", "label": "Other / Write-in...", "input_kind": "free_text"}]})
    with caplog.at_level("INFO"):
        _send({"card_id": rid})
    line = next(r.getMessage() for r in caplog.records if r.getMessage().startswith("push/send {"))
    logged = json.loads(line[len("push/send "):])
    assert (logged["category"], logged["options"], logged["free_text"], logged["fallback"]) == \
        ("card.options", 2, True, None)


def test_an_approve_card_pushes_approve_deny(env):
    _register(PHONE)
    _send({"card_id": _card(env.ledger)})
    assert env.fake.posts[0]["body"]["aps"]["category"] == "card.approve"


def _answer(payload):
    r = asyncio.run(G.handle_answer(_Req(payload)))
    return r.status, json.loads(r.body)


def test_an_answer_from_a_notification_button_is_recorded_as_one_and_a_repeat_changes_nothing(env, monkeypatch):
    monkeypatch.setattr(G.approval_resume, "fire_resume", lambda *a, **k: None)   # no agent is woken from a test
    rid = _card(env.ledger)
    assert _answer({"id": rid, "answer": "approve", "surface": "phone", "via": "notification"}) == \
        (200, {"ok": True, "applied": True, "id": rid, "snoozed": None})
    row = env.ledger.get(rid)
    assert row["answer"] == "approve" and row["answer_surface"] == "notification" and row["answered_by"] == "operator"
    status, again = _answer({"id": rid, "answer": "deny", "surface": "watch", "via": "notification"})
    assert (status, again["error"]) == (409, "already_answered")         # the apps read 409 as "already handled"
    assert env.ledger.get(rid)["answer"] == "approve"                    # never a second resolve
    status, other = _answer({"id": rid, "answer": "deny", "surface": "phone"})
    assert status == 200 and other["applied"] is False                   # other clients keep 200 {applied: false}


def test_a_banner_button_cannot_answer_a_card_that_must_be_opened(env, monkeypatch):
    """Review #767: an outward action attached to the card (even after its push went out) means the card is opened and
    read; the gateway refuses the banner's answer and the card keeps waiting. The same card answered in the app works."""
    monkeypatch.setattr(G.approval_resume, "fire_resume", lambda *a, **k: None)
    rid = _card(env.ledger)
    assert env.ledger.merge_evidence(rid, "action", {"hash": "h", "state": "asked"})   # attached after the push
    status, body = _answer({"id": rid, "answer": "approve", "surface": "phone", "via": "notification"})
    assert (status, body["error"]) == (403, "open_the_card")
    assert env.ledger.get(rid)["status"] == "pending"
    status, body = _answer({"id": rid, "answer": "approve", "surface": "phone"})
    assert status == 200 and body["applied"] is True


def test_a_ledger_row_whose_card_mirror_never_landed_still_refuses_the_banner(env, monkeypatch):
    monkeypatch.setattr(G.approval_resume, "fire_resume", lambda *a, **k: None)
    import outward_ledger
    monkeypatch.setattr(outward_ledger, "_approval_store", lambda: env.ledger)
    monkeypatch.setattr(outward_ledger, "_mirror", lambda row: None)          # the best-effort mirror failed
    rid = _card(env.ledger)
    outward_ledger.ask("send_email", {"to": "x"}, rid, "tester")
    assert "action" not in (json.loads(env.ledger.get(rid).get("evidence") or "{}") or {})
    status, body = _answer({"id": rid, "answer": "approve", "surface": "phone", "via": "notification"})
    assert (status, body["error"]) == (403, "open_the_card") and env.ledger.get(rid)["status"] == "pending"


def test_surface_stays_watch_or_phone_without_the_notification_marker(env, monkeypatch):
    monkeypatch.setattr(G.approval_resume, "fire_resume", lambda *a, **k: None)
    rid = _card(env.ledger)
    _answer({"id": rid, "answer": "approve", "surface": "notification"})   # a bare surface claim is not the marker
    assert env.ledger.get(rid)["answer_surface"] == "watch"
    assert G._gateway_answer_tags({"surface": "phone", "via": "notification"}) == ("notification", "operator")
    assert G._gateway_answer_tags({"surface": "phone", "via": "dashboard"}) == ("phone", "operator")


# --- ITEM 0 (d): a live permission prompt gets its own push -------------------------------------------------------
PERM_MENU = {"kind": "permission", "question": "Do you want to proceed? [Bash]",
             "context": "Bash command · from the general-purpose agent\n│ rm -f $RB/*.err\nDangerous rm operation",
             "options": [{"n": "1", "label": "Yes"}, {"n": "2", "label": "No"}], "selected_n": "1", "captured_at": 1.0}


@pytest.fixture
def perm_up(env, monkeypatch):
    shown = {"menu": dict(PERM_MENU)}

    class _AS:
        def get_agent_status(self, session):
            return {"state": "working", "pending_menu": shown["menu"] if session == "pm-x" else None}

    monkeypatch.setattr(G, "_agent_status", lambda: _AS())
    monkeypatch.setattr(G, "_PERM_INSTANCE_LEDGER", str(env.dir / "perm-ledger.json"), raising=False)
    return shown


def test_a_permission_prompt_that_is_up_is_pushed_as_an_open_only_card_with_its_row_id(env, perm_up):
    _register(PHONE)
    row = G._perm_pseudo_row("pm-x", PERM_MENU)
    status, body = _send({"perm_session": "pm-x", "perm_key": row["instance_id"]})
    assert status == 200 and body["sent"] == 1
    sent = env.fake.posts[0]
    assert sent["body"]["card_id"] == row["id"] and sent["body"]["kind"] == "permission"
    assert sent["body"]["deep_link"] == f"orchestra://card/{row['id']}"
    assert sent["body"]["aps"]["category"] == "card.open" and "options" not in sent["body"]
    assert sent["body"]["aps"]["alert"]["title"] == "pm-x: Bash command · from the general-purpose agent"
    assert sent["body"]["aps"]["alert"]["body"] == "Do you want to proceed? [Bash]"
    assert sent["headers"]["apns-collapse-id"] == row["id"][:64]


def test_a_prompt_that_changed_or_went_is_not_pushed(env, perm_up):
    _register(PHONE)
    assert _send({"perm_session": "pm-x", "perm_key": "0000000000000000:1"}) == (409, {"ok": False,
                                                                                         "reason": "not_pending"})
    perm_up["menu"] = None
    assert _send({"perm_session": "pm-x"})[0] == 409
    assert env.fake.posts == []


def test_a_prompt_no_device_may_answer_is_not_pushed(env, perm_up):
    _register(PHONE)
    perm_up["menu"] = {**PERM_MENU, "context": ""}                    # no command shown: terminal only
    assert _send({"perm_session": "pm-x"})[0] == 409
    perm_up["menu"] = {**PERM_MENU, "menu_family": "codex"}
    assert _send({"perm_session": "pm-x"})[0] == 409
    assert env.fake.posts == []



def test_a_screen_read_error_is_nothing_up_not_a_500(env, perm_up, monkeypatch):
    """r2 SF2: a 500 text body made the notifier record a refused push as 'may have sent'."""
    _register(PHONE)

    class _Boom:
        def get_agent_status(self, session):
            raise RuntimeError("tmux timed out")

    monkeypatch.setattr(G, "_agent_status", lambda: _Boom())
    assert _send({"perm_session": "pm-x"}) == (409, {"ok": False, "reason": "not_pending"})



def test_a_push_request_never_changes_the_prompts_instance_number(env, perm_up):
    """r3 SF-1: stamping on push bumped n under the notifier -> a second Telegram line for one prompt."""
    _register(PHONE)
    row = G._perm_pseudo_row("pm-x", PERM_MENU)                      # what a poll served: ...:1
    G._mark_instance_answered("pm-x", PERM_MENU["question"], PERM_MENU["context"])   # answered, then asked again
    before = (env.dir / "perm-ledger.json").read_text()
    status, body = _send({"perm_session": "pm-x", "perm_key": row["instance_id"]})     # the notifier still has n=1
    assert status == 200 and body["sent"] == 1
    assert (env.dir / "perm-ledger.json").read_text() == before
