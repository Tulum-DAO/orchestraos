"""Reopening a card the register peer (friday) answered by voice: the person's own act, never an agent's or friday's.

answered/resumed -> pending, the answer columns cleared, one "— RE-OPENED ... (voice answer)" history line,
evidence.voice_reopened (so `get` shows reopened_from_surface and friday never decides the card again), and the
author is told to undo what it started. A tap answer, a gate card, a settled ledger row or a race is refused."""
import json
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import approval_schema as AS  # noqa: E402
from approval_schema import ApprovalStore  # noqa: E402

CLI = str(HERE / "approval.py")

# The CLI runs with answer_caller's chain readers replaced: as the gateway process (no agent) or as an agent seat,
# whatever seat runs pytest.
_AS = ("import sys, runpy; sys.path.insert(0, {here!r}); import answer_caller as A; "
       "A.self_caller = lambda: A.Caller({agents!r}, False, 'test'); A.runtime_above = lambda pid=None, proc=None: ''; "
       "import approval_resume as R; R._msg_store = lambda: type('M', (), {{'send': lambda self, **k: "
       "open({mail!r}, 'a').write(__import__('json').dumps(k) + '\\n')}})(); "
       "sys.argv = [{cli!r}] + sys.argv[1:]; runpy.run_path({cli!r}, run_name='__main__')")


@pytest.fixture
def data(tmp_path, monkeypatch):
    (tmp_path / "state").mkdir()
    monkeypatch.setenv("APPROVAL_DDL_ARMED", "all")
    monkeypatch.setenv("ORCHESTRA_DIR", str(tmp_path))
    return tmp_path


@pytest.fixture
def store(data):
    s = ApprovalStore(db_path=str(data / "state" / "tasks.db"))
    s.migrate()
    return s


def _env(data):
    import os
    env = {k: v for k, v in os.environ.items() if k != "ORCHESTRA_AGENT_ID"}
    env.update(APPROVAL_DB_PATH=str(data / "state" / "tasks.db"), ORCHESTRA_DIR=str(data), ORCH_DIR=str(data),
               APPROVAL_DDL_ARMED="all", GATE_CARDS_NOTIFY="0", APPROVAL_RESUME_BLOCK_REAL_SEAMS="1")
    env.pop("TMUX_PANE", None)
    return env


def cli(data, *argv, as_agent=None):
    code = _AS.format(here=str(HERE), cli=CLI, agents=(as_agent,) if as_agent else (),
                      mail=str(data / "mail.jsonl"))
    p = subprocess.run([sys.executable, "-c", code, *argv], env=_env(data), capture_output=True, text=True,
                       timeout=60)
    if argv and argv[0] == "reopen-voice":
        return p.returncode, json.loads(p.stdout), p    # WHOLE stdout: the API bridge parses it whole (no banner)
    lines = p.stdout.strip().splitlines()
    return p.returncode, (json.loads(lines[-1]) if lines and lines[-1].startswith("{") else {}), p


def mail(data):
    """The reopen notices the CLI sent (the stubbed message store)."""
    f = data / "mail.jsonl"
    rows = [json.loads(x) for x in f.read_text().splitlines()] if f.exists() else []
    return [r for r in rows if r.get("type") == "approval_reopened"]      # the answer's own resume mail is not ours


def voiced(data, store, quote="yes, send it"):
    rid = store.create("dev", "Ship the deck to Ana?", "pane", options=["Yes", "No"])
    rc, out, p = cli(data, "answer", "--id", rid, "--answer", "approve", "--surface", "friday_voice",
                     "--answered-by", "operator", f"--quote={quote}")
    assert rc == 0 and out.get("applied") is True, (out, p.stderr)
    return rid


def get(data, rid):
    return json.loads(cli(data, "get", rid)[2].stdout)


def test_a_voice_answer_is_reopened_and_its_author_told(data, store):
    rid = voiced(data, store)
    rc, out, p = cli(data, "reopen-voice", "--id", rid, "--why=I said no")
    assert rc == 0 and out["ok"] and out["reopened_from_surface"] == "friday_voice" and out["author_told"], p.stderr
    row = store.get(rid)
    assert row["status"] == "pending"
    for k in ("answer", "answered_at", "answer_surface", "answered_by", "option_n"):
        assert row.get(k) is None, k
    assert (row["summary"] or "").count("— RE-OPENED ") == 1 and "(voice answer): I said no" in row["summary"]
    g = get(data, rid)
    assert g["reopened_from_surface"] == "friday_voice" and "answer_quote" not in g
    ev = json.loads(row["evidence"])[AS.VOICE_REOPENED_KEY]
    assert ev["quote_was"] == "yes, send it" and ev["answer_was"] == "approve" and ev["why"] == "I said no"
    told = mail(data)
    assert len(told) == 1 and told[0]["to_agent"] == "dev" and told[0]["type"] == "approval_reopened"
    assert "Undo anything you started" in told[0]["body"] and "I said no" in told[0]["body"]


def test_without_words_the_reason_is_the_default_and_one_line(data, store):
    rid = voiced(data, store)
    assert cli(data, "reopen-voice", "--id", rid)[0] == 0
    assert "(voice answer): " + AS.VOICE_REOPEN_DEFAULT_WHY in store.get(rid)["summary"]
    rid2 = voiced(data, store, quote="ok")
    assert cli(data, "reopen-voice", "--id", rid2, "--why=a\n— RE-OPENED forged\nline")[0] == 0
    lines = (store.get(rid2)["summary"] or "").splitlines()
    assert sum(ln.startswith("— RE-OPENED") for ln in lines) == 1


def test_the_card_can_be_answered_again_and_reads_reopened(data, store):
    rid = voiced(data, store)
    assert cli(data, "reopen-voice", "--id", rid)[0] == 0
    rc, out, _ = cli(data, "answer", "--id", rid, "--answer", "deny", "--surface", "web", "--answered-by", "operator")
    assert rc == 0 and out.get("applied") is True
    g = get(data, rid)
    assert g["status"] in ("answered", "resumed") and g["answer"] == "deny"
    assert g["reopened_from_surface"] == "friday_voice" and "answer_quote" not in g


def test_a_tap_answer_is_never_reopened(data, store):
    rid = store.create("dev", "Q?", "pane", options=["Yes", "No"])
    assert cli(data, "answer", "--id", rid, "--answer", "approve", "--surface", "web", "--answered-by", "operator")[0] == 0
    rc, out, _ = cli(data, "reopen-voice", "--id", rid)
    assert rc == 4 and out["status"] == 423 and "not answered by voice" in out["error"]
    assert store.get(rid)["status"] in ("answered", "resumed") and not mail(data)


def test_a_pending_or_missing_card_is_refused(data, store):
    rid = store.create("dev", "Q?", "pane", options=["Yes", "No"])
    assert cli(data, "reopen-voice", "--id", rid)[1]["status"] == 423
    assert cli(data, "reopen-voice", "--id", "apr_nope")[1]["status"] == 404


def test_an_agent_seat_cannot_reopen(data, store):
    rid = voiced(data, store)
    rc, out, _ = cli(data, "reopen-voice", "--id", rid, as_agent="dev")
    assert rc == 4 and out["status"] == 403 and out["why"] == "agent:dev"
    assert store.get(rid)["status"] in ("answered", "resumed") and not mail(data)


def test_a_settled_ledger_row_or_an_unreadable_ledger_refuses(store):
    import watch_gateway as WG
    c = sqlite3.connect(store.db_path)
    c.row_factory = sqlite3.Row

    def card():
        rid = store.create("dev", "Q?", "pane", options=["Yes", "No"])
        now = AS._now()
        c.execute("UPDATE approval_requests SET status='answered', answer='approve', answered_at=?, "
                  "answer_surface='friday_voice', evidence=? WHERE id=?",
                  [now, json.dumps({AS.VOICE_EVIDENCE_KEY: {"quote": "yes", "at": now}}), rid])
        c.commit()
        return rid
    for held, why in ((True, "cannot be unsent"), (None, "cannot be read")):
        ok, reason, _ = AS.reopen_voice_answer(c, card(), ledger_has_card=lambda _r, h=held: h)
        assert not ok and why in reason
    ok, _, _ = AS.reopen_voice_answer(c, card(), ledger_has_card=lambda _r: False)
    assert ok
    assert WG._ledger_has_card  # the gateway's own reader exists (the route passes it)


def test_a_tap_landing_first_wins_the_race(store):
    c = sqlite3.connect(store.db_path)
    c.row_factory = sqlite3.Row
    rid = store.create("dev", "Q?", "pane", options=["Yes", "No"])
    now = AS._now()
    c.execute("UPDATE approval_requests SET status='answered', answer='approve', answered_at=?, "
              "answer_surface='friday_voice', evidence=? WHERE id=?",
              [now, json.dumps({AS.VOICE_EVIDENCE_KEY: {"quote": "yes", "at": now}}), rid])
    c.commit()
    real = c.execute

    class Racing:
        """Lands another answer between the read and the compare-and-set."""
        row_factory = sqlite3.Row

        def execute(self, q, args=()):
            if q.lstrip().startswith("UPDATE approval_requests SET status='pending'"):
                real("UPDATE approval_requests SET answered_at=? WHERE id=?", [AS._now() + "x", rid])
            return real(q, args)

        def commit(self):
            c.commit()
    ok, reason, _ = AS.reopen_voice_answer(Racing(), rid)
    assert not ok and "changed under us" in reason


def test_a_gate_card_is_never_reopened(store, monkeypatch):
    c = sqlite3.connect(store.db_path)
    c.row_factory = sqlite3.Row
    rid = store.create("dev", "Q?", "pane", options=["Yes", "No"])
    now = AS._now()
    c.execute("UPDATE approval_requests SET status='answered', answer='approve', answered_at=?, "
              "answer_surface='friday_voice', evidence=? WHERE id=?",
              [now, json.dumps({AS.VOICE_EVIDENCE_KEY: {"quote": "yes", "at": now}}), rid])
    c.commit()
    monkeypatch.setattr(AS, "is_gate_row", lambda row: True)
    ok, reason, _ = AS.reopen_voice_answer(c, rid)
    assert not ok and "safety-gate" in reason


# --------------------------------------------------------------------------- the gateway route


@pytest.fixture
def gw(data, store, monkeypatch):
    import watch_gateway as WG
    monkeypatch.setattr(WG, "ApprovalStore", lambda *a, **k: ApprovalStore(db_path=store.db_path))
    sent = []
    monkeypatch.setattr(WG.approval_resume, "deliver_voice_reopened", lambda row, why: sent.append((row["id"], why)))
    return WG, sent


class _Req:
    def __init__(self, rid, principal, body=None):
        self.match_info = {"id": rid}
        self._principal, self._body = principal, body
        self.can_read_body = body is not None
        self.headers = {}

    def __contains__(self, k):
        return k == "principal"

    def __getitem__(self, k):
        return self._principal

    async def json(self):
        return self._body


async def test_the_fleet_bearer_reopens_only_from_the_person_app(data, store, gw, monkeypatch):
    WG, sent = gw
    monkeypatch.setattr(WG, "_authorized", lambda r: True)
    legacy = {"id": "legacy", "label": "fleet", "scopes": ["*"]}
    rid = voiced(data, store)
    monkeypatch.setattr(WG, "_person_surface", lambda r: False)
    r = await WG.handle_approval_reopen(_Req(rid, legacy))
    assert r.status == 403 and store.get(rid)["status"] in ("answered", "resumed"), "an agent curling the fleet bearer"
    monkeypatch.setattr(WG, "_person_surface", lambda r: True)
    r = await WG.handle_approval_reopen(_Req(rid, legacy))
    assert r.status == 200 and store.get(rid)["status"] == "pending", "the phone/watch app on the fleet bearer"


async def test_the_route_reopens_for_a_device_and_refuses_friday(data, store, gw, monkeypatch):
    WG, sent = gw
    monkeypatch.setattr(WG, "_authorized", lambda r: True)
    monkeypatch.setattr(WG, "_person_surface", lambda r: False)       # a paired device token needs no app signal
    rid = voiced(data, store)
    r = await WG.handle_approval_reopen(_Req(rid, {"id": "f1", "label": "friday", "scopes": ["approve"]}))
    assert r.status == 403 and store.get(rid)["status"] in ("answered", "resumed")
    r = await WG.handle_approval_reopen(_Req(rid, {"id": "p1", "label": "shaw-phone", "scopes": ["approve"]},
                                             {"why": "wrong one"}))
    body = json.loads(r.body)
    assert r.status == 200 and body["ok"] and store.get(rid)["status"] == "pending", body
    assert sent == [(rid, "wrong one")]
    r = await WG.handle_approval_reopen(_Req(rid, {"id": "p1", "label": "shaw-phone", "scopes": ["approve"]}))
    assert r.status == 423, "already pending: refused with 423, never 409 (read as 'already answered')"


def test_the_route_is_declared_and_advertised():
    import watch_gateway as WG
    assert WG.ROUTE_SCOPES[("POST", "/approvals/{id}/reopen")] == "approve"
    src = Path(WG.__file__).read_text()
    assert '"voice_reopen"' in src and 'add_post("/approvals/{id}/reopen", handle_approval_reopen)' in src


def test_who_may_reopen(monkeypatch):
    import answer_caller as A
    import watch_gateway as WG
    monkeypatch.setattr(A, "self_caller", lambda: A.Caller((), False, ""))
    monkeypatch.setattr(A, "runtime_above", lambda pid=None, proc=None: "")
    assert WG._person_caller_refusal(None) is None, "the person's own shell / a service"
    assert WG._person_caller_refusal(lambda: A.Caller((), False, "peer")) is None, "the API bridge's person peer"
    monkeypatch.setattr(A, "runtime_above", lambda pid=None, proc=None: "claude")
    assert WG._person_caller_refusal(lambda: A.Caller((), False, "remote")) == "agent_runtime:claude", \
        "a seat naming a remote --peer is still a seat"
    monkeypatch.setattr(A, "runtime_above", lambda pid=None, proc=None: "")
    assert WG._person_caller_refusal(lambda: A.Caller(("dev",), False, "peer")) == "agent:dev"
    assert WG._person_caller_refusal(lambda: A.Caller((), True, "peer")).startswith("caller_unknown")
    monkeypatch.setattr(A, "runtime_above", lambda pid=None, proc=None: "codex")
    assert WG._person_caller_refusal(None) == "agent_runtime:codex"
    monkeypatch.setattr(A, "runtime_above", lambda pid=None, proc=None: None)
    assert WG._person_caller_refusal(None) == "caller_unknown:runtime_chain"


# --------------------------------------------------------------------------- the receipt push


def _voice_row(store, data, **kw):
    rid = voiced(data, store, **kw)
    return store.get(rid)


def test_the_receipt_says_who_answered_what_with_a_reopen_category(data, store):
    import apns_sender as A
    row = _voice_row(store, data)
    card = A.card_from_voice_receipt(row)
    assert card["category"] == A.CATEGORY_VOICE_RECEIPT and card["title"] == "Friday answered"
    assert card["body"].startswith("Ship the deck to Ana?: ") and card["id"] == row["id"]
    payload = A.card_payload(card)
    assert payload["aps"]["category"] == "card.voice_receipt" and payload["deep_link"].endswith(row["id"])


def test_one_receipt_per_voice_answer_and_none_for_a_tap(data, store, monkeypatch):
    import watch_gateway as WG
    import scripts.apns_sender as A          # the module the gateway imports (scripts.* path)
    monkeypatch.setattr(WG, "ApprovalStore", lambda *a, **k: ApprovalStore(db_path=store.db_path))
    sent = []
    monkeypatch.setattr(WG, "_voice_receipt_send", lambda A_, card: sent.append(card) or {"sent": 1})
    monkeypatch.setattr(WG, "_VOICE_RECEIPTS_SENT", set())
    monkeypatch.setattr(WG, "_VOICE_RECEIPTS_INFLIGHT", set())
    row = _voice_row(store, data)
    WG._voice_receipt_blocking(row["id"])
    WG._voice_receipt_blocking(row["id"])                    # a replayed decide (same ref): no second push
    assert [c["id"] for c in sent] == [row["id"]] and sent[0]["category"] == A.CATEGORY_VOICE_RECEIPT
    tap = store.create("dev", "Q?", "pane", options=["Yes", "No"])
    assert cli(data, "answer", "--id", tap, "--answer", "approve", "--surface", "web", "--answered-by", "operator")[0] == 0
    WG._voice_receipt_blocking(tap)
    assert len(sent) == 1, "a tap answer is the person's own: no receipt"


async def test_a_decide_200_schedules_the_receipt_and_a_refusal_does_not(monkeypatch):
    import watch_gateway as WG
    calls = []
    monkeypatch.setattr(WG, "_voice_receipt_blocking", lambda cid: calls.append(cid))
    results = iter([(200, {"card_id": "apr_x"}), (409, {"error": "already answered", "card_id": "apr_y"}),
                    (200, {"id": "obl_1"})])

    class Api:
        def decide(self, p, b): return next(results)
        commission = set_status = card = obligation_action = decide
    monkeypatch.setattr(WG, "_peer_api", lambda: Api())

    async def route(request, call, *, body=False):
        call("friday", {})
        return "resp"
    monkeypatch.setattr(WG, "_peer_route", route)

    def req(path):
        res = type("Res", (), {"canonical": path})()
        return type("Req", (), {"match_info": type("MI", (), {"route": type("R", (), {"resource": res})()})()})()
    assert await WG.handle_register_post(req("/register/decide")) == "resp"
    await WG.handle_register_post(req("/register/decide"))
    await WG.handle_register_post(req("/register/commission"))
    import asyncio
    await asyncio.sleep(0.2)
    assert calls == ["apr_x"]


def test_a_retired_or_discarded_voice_card_is_not_reopened(data, store):
    for status in ("retired", "discarded", "expired"):
        rid = voiced(data, store)
        c = sqlite3.connect(store.db_path)
        c.execute("UPDATE approval_requests SET status=? WHERE id=?", [status, rid])
        c.commit()
        c.close()
        rc, out, _ = cli(data, "reopen-voice", "--id", rid)
        assert rc == 4 and out["status"] == 423 and "only an answered card" in out["error"], (status, out)
        assert store.get(rid)["status"] == status



def test_a_receipt_that_reached_nothing_is_tried_again_on_the_next_replay(data, store, monkeypatch):
    import watch_gateway as WG
    monkeypatch.setattr(WG, "ApprovalStore", lambda *a, **k: ApprovalStore(db_path=store.db_path))
    tries = []
    outcomes = iter([{"sent": 0, "reason": "no_tokens"}, {"sent": 1}, {"sent": 1}])
    monkeypatch.setattr(WG, "_voice_receipt_send", lambda A_, card: tries.append(card["id"]) or next(outcomes))
    monkeypatch.setattr(WG, "_VOICE_RECEIPTS_SENT", set())
    monkeypatch.setattr(WG, "_VOICE_RECEIPTS_INFLIGHT", set())
    row = _voice_row(store, data)
    for _ in range(3):
        WG._voice_receipt_blocking(row["id"])
    assert tries == [row["id"], row["id"]], "nothing reached: tried again; reached once: never again"


def test_the_receipt_is_never_swapped_for_a_burst_summary(monkeypatch):
    import watch_gateway as WG
    import scripts.apns_sender as A
    cfg = type("C", (), {"problem": lambda self: None})()
    monkeypatch.setattr(A, "load_config", lambda *a, **k: cfg)

    class Cap:
        def decide(self, now=None):
            raise AssertionError("the burst cap must not decide a voice receipt")
    monkeypatch.setattr(WG, "_apns_state", lambda c: ("prov", "post", Cap()))
    monkeypatch.setattr(WG, "push_targets", lambda: [{"token": "t", "platform": "ios", "env": "prod"}])
    monkeypatch.setattr(A, "choose_targets", lambda toks: toks)
    monkeypatch.setattr(WG, "_push_store", lambda: type("S", (), {"remove_unregistered": lambda self, t: None})())
    got = {}

    def send_card(card, targets, **kw):
        got["card"] = card
        return {"sent": 1, "failed": 0, "results": [], "category": card["category"]}
    monkeypatch.setattr(A, "send_card", send_card)
    out = WG._voice_receipt_send(A, {"id": "apr_r", "kind": "voice_receipt", "category": A.CATEGORY_VOICE_RECEIPT})
    assert out["sent"] == 1 and got["card"]["category"] == "card.voice_receipt"


def test_a_reopen_resets_the_resume_count(data, store):
    rid = voiced(data, store)
    c = sqlite3.connect(store.db_path)
    c.execute("UPDATE approval_requests SET resume_attempts=4 WHERE id=?", [rid])
    c.commit()
    c.close()
    assert cli(data, "reopen-voice", "--id", rid)[0] == 0
    assert store.get(rid)["resume_attempts"] == 0, "a left-over count would escalate the next answer"



def test_an_agent_seat_naming_a_remote_peer_cannot_reopen(data, store):
    rid = voiced(data, store)
    rc, out, _ = cli(data, "reopen-voice", "--id", rid, "--peer", "8.8.8.8:1:1", as_agent="dev")
    assert rc == 4 and out["status"] == 403 and out["why"] == "agent:dev"


def test_a_reopen_restarts_the_expiry_clock(data, store):
    rid = voiced(data, store)
    c = sqlite3.connect(store.db_path)
    c.execute("UPDATE approval_requests SET created_at='2026-01-01T00:00:00+00:00', "
              "expires_at='2026-01-02T00:00:00+00:00' WHERE id=?", [rid])
    c.commit()
    c.close()
    assert cli(data, "reopen-voice", "--id", rid)[0] == 0
    from datetime import datetime, timezone, timedelta
    exp = datetime.fromisoformat(store.get(rid)["expires_at"])
    assert exp > datetime.now(timezone.utc) + timedelta(hours=23), "the card's own 24 h TTL, from now"


def test_a_pane_bridged_menu_is_not_reopened(store):
    c = sqlite3.connect(store.db_path)
    c.row_factory = sqlite3.Row
    rid = store.create("dev", "Q?", "pane", options=["Yes", "No"])
    now = AS._now()
    c.execute("UPDATE approval_requests SET status='answered', answer='approve', answered_at=?, origin='menu_bridge', "
              "answer_surface='friday_voice', evidence=? WHERE id=?",
              [now, json.dumps({AS.VOICE_EVIDENCE_KEY: {"quote": "yes", "at": now}}), rid])
    c.commit()
    ok, reason, _ = AS.reopen_voice_answer(c, rid)
    assert not ok and "pane-bridged" in reason


def test_a_resume_that_lands_after_the_reopen_does_not_stamp_the_card(data, store):
    rid = voiced(data, store)
    assert cli(data, "reopen-voice", "--id", rid)[0] == 0
    store.mark_resumed_fired(rid)                       # the watchdog's fire that was already in flight
    row = store.get(rid)
    assert row["status"] == "pending" and row["resumed_at"] is None and row["resume_attempts"] == 0


async def test_the_detail_route_shows_the_words_then_the_reopen(data, store, gw, monkeypatch):
    WG, sent = gw
    monkeypatch.setattr(WG, "_authorized", lambda r: True)

    async def detail(rid):
        r = await WG.handle_approval_detail(_Req(rid, None))
        assert r.status == 200, r.body
        return json.loads(r.body)["approval"]

    rid = voiced(data, store, quote="yes, send it")
    a = await detail(rid)
    assert a["answer_quote"] == "yes, send it" and a["reopened_from_surface"] is None
    assert isinstance(a["evidence"], dict), "the evidence column is still parsed for the app"
    rc, out, p = cli(data, "reopen-voice", "--id", rid, "--why=not that")
    assert rc == 0 and out["ok"], p.stderr
    a = await detail(rid)
    assert a["answer_quote"] is None and a["reopened_from_surface"] == "friday_voice"
    tap = store.create("dev", "Book the room?", "pane", options=["Yes", "No"])
    rc, out, p = cli(data, "answer", "--id", tap, "--answer", "approve", "--surface", "phone")
    assert rc == 0, p.stderr
    a = await detail(tap)
    assert a["answer_quote"] is None and a["reopened_from_surface"] is None


def test_a_cheap_retry_or_escalation_after_the_reopen_does_not_stamp_the_card(data, store):
    rid = voiced(data, store)
    assert cli(data, "reopen-voice", "--id", rid)[0] == 0
    store.stamp_retry(rid)                              # the in-flight fire found the pane busy
    store.mark_escalated(rid)                           # the stuck-answer backstop fired in the same window
    row = store.get(rid)
    assert row["status"] == "pending" and row["last_attempt_at"] is None and row["escalated_at"] is None
