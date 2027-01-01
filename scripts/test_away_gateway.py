"""GET /away, the /presence foreground signal, and the operator-actions ledger, through the REAL app (scope
middleware, real DeviceStore). RFC 0002; gm msg_8a661e3c + msg_71cd9caa conditions."""
import asyncio
import json
import sys
from pathlib import Path

import pytest
from aiohttp.test_utils import TestClient, TestServer

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import scripts.watch_gateway as G  # noqa: E402
from scripts.device_tokens import DeviceStore  # noqa: E402

FLEET = "fleet-bearer-0123456789abcdef-for-tests"


@pytest.fixture
def box(tmp_path, monkeypatch):
    data = tmp_path / "data"
    (data / "state").mkdir(parents=True)
    tok = tmp_path / "gateway-token"
    tok.write_text(FLEET)
    monkeypatch.setenv("ORCHESTRA_DIR", str(data))
    # Arm the human_task columns in the fixture: on a dev box a ~/runtime sentinel arms them, on CI nothing does, and
    # without blocks_what a human task is never "stuck", so every card folded there (the CI red on #1023 r1-r3).
    monkeypatch.setenv("APPROVAL_DDL_ARMED", "all")
    monkeypatch.setattr(G, "ORCH_DIR", data)
    monkeypatch.setattr(G, "TOKEN_FILE", tok)
    monkeypatch.setitem(G._agents_cache, "data", [{"id": "gm", "state": "working"}])
    monkeypatch.setattr(G, "_tmux_session_names", lambda: {"gm"})
    monkeypatch.setattr(G, "_protected_refusal", lambda request, session: None)
    # The chat replies come from the API over loopback: never the live one from a test (a test that reads replies
    # sets its own). The Now tray's fingerprint is module state: each test starts with none.
    monkeypatch.setattr(G, "_away_replies", lambda agent, start, **_k: None)
    monkeypatch.setitem(G._tray_fp, "fp", None)
    monkeypatch.setitem(G._tray_fp, "at", 0.0)
    monkeypatch.setitem(G._tray_fp, "refreshing", False)
    monkeypatch.setitem(G._tray_fp, "peek_at", 0.0)
    monkeypatch.setitem(G._events_listeners, "n", 0)
    monkeypatch.setitem(G._tray_stream_seen, "at", 0.0)
    monkeypatch.setattr(G, "_away_replies_cache", {})
    # A synthetic zone and label (never a real place beside a clock): the tray reads it through _tray_tz.
    monkeypatch.delenv("ORCHESTRA_OPERATOR_TZ", raising=False)
    monkeypatch.delenv("ORCHESTRA_OPERATOR_LOCATION_FILE", raising=False)
    (data / "state" / "shaw-location.json").write_text('{"tz": "Etc/GMT+5", "label": "ZT"}')
    store = DeviceStore(data / "state" / "devices")
    dev_id, dev_tok = store.mint("iPad", ["read", "message"])
    return {"data": data, "dev_id": dev_id, "dev": dev_tok, "fleet": FLEET}


def _call(box, method, path, token="fleet", body=None, headers=None, params=None):
    async def go():
        async with TestClient(TestServer(G.build_app())) as c:
            h = dict(headers or {})
            if token:
                h["Authorization"] = f"Bearer {box[token]}"
            r = await c.request(method, path, json=body, headers=h, params=params)
            try:
                return r.status, await r.json()
            except Exception:
                return r.status, None
    return asyncio.run(go())


def _ledger(box):
    p = box["data"] / "state" / "operator-actions.jsonl"
    return [json.loads(l) for l in p.read_text().splitlines()] if p.exists() else []


# ---- /away ------------------------------------------------------------------------------------------

def test_away_is_read_scoped_and_refuses_anonymous(box):
    assert _call(box, "GET", "/away", token=None)[0] == 401
    status, body = _call(box, "GET", "/away", token="dev")
    assert status == 200 and body["ok"] and body["anchor"] is None and body["reason"] == "no_action_yet"
    assert G.ROUTE_SCOPES[("GET", "/away")] == "read"


def test_away_rejects_an_unknown_anchor_mode(box):
    assert _call(box, "GET", "/away", params={"anchor": "everything"})[0] == 400


def test_away_for_one_agent_anchors_on_your_last_send_to_it(box, monkeypatch):
    monkeypatch.setattr(G, "verified_inject", lambda s, t, f=False, source="mail", **k: (True, {"verified": True}))
    assert _call(box, "POST", "/agent-message", token="dev", body={"session": "gm", "text": "fix the card"},
                 headers={"X-Surface": "phone"})[0] == 200
    with open(box["data"] / "state" / "operator-actions.jsonl", "a") as f:     # a newer send to another agent
        f.write(json.dumps({"kind": "message", "at": "2099-01-01T00:00:00Z", "target": "pm-alpha",
                            "said": "ship alpha", "device": None, "surface": "phone"}) + "\n")
    assert _call(box, "GET", "/away")[1]["anchor"]["target"] == "pm-alpha"
    status, body = _call(box, "GET", "/away", params={"agent": "gm"})
    assert status == 200 and (body["anchor"]["target"], body["anchor"]["said"]) == ("gm", "fix the card")


def test_away_refuses_an_agent_that_is_not_an_agent_id(box):
    for bad in ("../x", "-lead", "a b", "x" * 101):
        assert _call(box, "GET", "/away", params={"agent": bad})[0] == 400, bad


# ---- the ledger: delivered or held only ---------------------------------------------------------------

def test_a_delivered_send_from_a_device_is_the_anchor_with_its_device(box, monkeypatch):
    monkeypatch.setattr(G, "verified_inject", lambda s, t, f=False, source="mail", **k: (True, {"verified": True}))
    status, _ = _call(box, "POST", "/agent-message", token="dev", body={"session": "gm", "text": "fix the card"},
                      headers={"X-Surface": "phone"})
    assert status == 200
    [row] = _ledger(box)
    assert row["device"] == f"{box['dev_id']}:iPad" and row["said"] == "fix the card" and row["surface"] == "phone"
    status, body = _call(box, "GET", "/away")
    a = body["anchor"]
    assert (a["kind"], a["device"], a["device_source"], a["said"], a["target"]) == \
        ("message", "iPad", "answer_device", "fix the card", "gm")
    assert a["outcome"]["state"] == "working"


def test_the_fleet_bearer_stamps_no_device_and_never_the_token(box, monkeypatch):
    monkeypatch.setattr(G, "verified_inject", lambda s, t, f=False, source="mail", **k: (True, {}))
    _call(box, "POST", "/agent-message", body={"session": "gm", "text": "hi"})
    [row] = _ledger(box)
    assert row["device"] is None
    assert FLEET not in (box["data"] / "state" / "operator-actions.jsonl").read_text()


def test_a_refused_send_writes_nothing(box, monkeypatch):
    monkeypatch.setattr(G, "verified_inject", lambda s, t, f=False, source="mail", **k: (False, {"reason": "unverified"}))
    status, _ = _call(box, "POST", "/agent-message", body={"session": "gm", "text": "lost"})
    assert status == 502 and _ledger(box) == []


def test_a_busy_send_without_hold_writes_nothing(box, monkeypatch):
    monkeypatch.setattr(G, "verified_inject", lambda s, t, f=False, source="mail", **k: (False, {"reason": "busy", "state": "working"}))
    status, _ = _call(box, "POST", "/agent-message", body={"session": "gm", "text": "later"})
    assert status == 409 and _ledger(box) == []


def test_a_held_send_is_recorded(box, monkeypatch):
    monkeypatch.setattr(G, "verified_inject", lambda s, t, f=False, source="mail", **k: (False, {"reason": "busy", "state": "working"}))
    monkeypatch.setattr(G, "_hold_for_boundary", lambda *a, **k: "msg_held")
    status, body = _call(box, "POST", "/agent-message",
                         body={"session": "gm", "text": "when you're free", "accepts": ["held"]})
    assert status == 200 and body["held"] and [r["said"] for r in _ledger(box)] == ["when you're free"]


# ---- /presence --------------------------------------------------------------------------------------

def _focus(box):
    p = box["data"] / "state" / "operator-presence.json"
    return json.loads(p.read_text()) if p.exists() else {}


def test_a_body_without_viewing_leaves_the_focus_unchanged(box):
    _call(box, "POST", "/presence", body={"viewing": "dev-seat"})
    before = _focus(box)
    assert before.get("viewing") == "dev-seat"
    status, _ = _call(box, "POST", "/presence", token="dev", body={"foreground": True})
    assert status == 200 and _focus(box) == before


def test_viewing_null_still_clears_the_focus(box):
    _call(box, "POST", "/presence", body={"viewing": "dev-seat"})
    _call(box, "POST", "/presence", body={"viewing": None})
    assert "viewing" not in _focus(box)


def test_foreground_is_stored_in_its_own_file_keyed_by_device_or_web_client(box):
    _call(box, "POST", "/presence", token="dev", body={"foreground": True}, headers={"X-Surface": "phone"})
    _call(box, "POST", "/presence", body={"foreground": True, "surface": "web", "client_id": "c-123",
                                          "label": "Chrome on macOS"})
    pres = json.loads((box["data"] / "state" / "away-presence.json").read_text())
    assert set(pres) == {f"device:{box['dev_id']}", "web:c-123"}
    assert pres[f"device:{box['dev_id']}"]["label"] == "iPad"
    assert pres["web:c-123"]["label"] == "Chrome on macOS"
    assert not (box["data"] / "state" / "operator-presence.json").exists()
    status, body = _call(box, "GET", "/away", params={"anchor": "screen"})
    assert body["anchor"]["kind"] == "screen"


def test_foreground_with_viewing_in_the_same_body_still_leaves_focus_alone(box):
    _call(box, "POST", "/presence", body={"viewing": "dev-seat"})
    before = _focus(box)
    _call(box, "POST", "/presence", token="dev", body={"foreground": True, "viewing": "someone-else"})
    assert _focus(box) == before


def test_web_presence_without_a_client_id_is_refused(box):
    status, body = _call(box, "POST", "/presence", body={"foreground": True, "surface": "web"})
    assert status == 400 and not (box["data"] / "state" / "away-presence.json").exists()


def test_ledger_and_presence_writes_run_off_the_event_loop(box, monkeypatch):
    import threading
    import away as AW
    seen = []
    monkeypatch.setattr(AW, "record_message", lambda *a, **k: seen.append(threading.current_thread().name))
    monkeypatch.setattr(AW, "record_presence", lambda *a, **k: seen.append(threading.current_thread().name))
    monkeypatch.setattr(G, "verified_inject", lambda s, t, f=False, source="mail", **k: (True, {}))
    _call(box, "POST", "/agent-message", token="dev", body={"session": "gm", "text": "hi"})
    _call(box, "POST", "/presence", token="dev", body={"foreground": True})
    assert len(seen) == 2 and all(n != "MainThread" for n in seen), seen


def test_a_ledger_that_cannot_be_written_never_fails_a_delivered_send(box, monkeypatch):
    import away as AW

    def boom(*a, **k):
        raise OSError("disk full")
    monkeypatch.setattr(AW, "record_message", boom)
    monkeypatch.setattr(G, "verified_inject", lambda s, t, f=False, source="mail", **k: (True, {"verified": True}))
    status, body = _call(box, "POST", "/agent-message", body={"session": "gm", "text": "still delivered"})
    assert status == 200 and body["ok"] is True and body["delivered"] is True


# ---- last_user_message_at (ios-watch-dev msg_a94aba91): who sent it ------------------------------

@pytest.mark.parametrize("token,headers,person", [
    ("dev", {}, True),                                        # a paired device
    ("fleet", {"X-Actor": "operator:web"}, True),             # the web chat / dashboard terminal
    ("fleet", {"X-Actor": "app:ios"}, True),
    ("fleet", {}, False),                                     # the bare fleet token: automation holds it
    ("fleet", {"X-Actor": "automation:boundary-delivery"}, False),
])
def test_each_send_says_whether_a_person_sent_it(box, monkeypatch, token, headers, person):
    monkeypatch.setattr(G, "verified_inject", lambda s, t, f=False, source="mail", **k: (True, {}))
    status, _ = _call(box, "POST", "/agent-message", token=token, body={"session": "gm", "text": "hello"}, headers=headers)
    assert status == 200
    [row] = _ledger(box)
    assert row["person"] is person


def test_agents_rows_carry_the_last_person_message(box, monkeypatch):
    monkeypatch.setattr(G, "verified_inject", lambda s, t, f=False, source="mail", **k: (True, {}))
    _call(box, "POST", "/agent-message", body={"session": "gm", "text": "from a person"}, headers={"X-Actor": "operator:web"})
    first = _ledger(box)[-1]["at"]
    _call(box, "POST", "/agent-message", body={"session": "gm", "text": "from automation"})   # later, not a person
    rows = [{"id": "gm", "tmux_session": "gm"}, {"id": "other", "tmux_session": "other"}]
    G._stamp_last_user_message(rows)
    assert rows[0]["last_user_message_at"] == first
    assert "last_user_message_at" not in rows[1]


def test_away_passes_since_through_and_refuses_a_bad_one(box, monkeypatch):
    seen = []
    import away as AW
    real = AW.build
    monkeypatch.setattr(AW, "build", lambda *a, **k: seen.append(k.get("since")) or real(*a, **k))
    assert _call(box, "GET", "/away", params={"since": "2026-12-02T21:00:00Z"})[0] == 200
    assert _call(box, "GET", "/away")[0] == 200
    assert seen == [AW.epoch("2026-12-02T21:00:00Z"), None]
    for bad in ("yesterday", "2026-13-40T00:00:00Z", "x" * 70, "2026-12-02T21:00:00"):   # unzoned: refused
        assert _call(box, "GET", "/away", params={"since": bad})[0] == 400, bad


def test_away_reads_one_agents_replies_from_the_api_for_the_apps_too(box, monkeypatch):
    """ios-watch-dev msg_e8c2a0b3: the apps reach only this gateway, so GET /away carries the same replies the web
    gets (one builder). The replies come from the API's chat reader."""
    import away as AW
    monkeypatch.setattr(AW, "min_away_s", lambda: 0)
    asked = []
    monkeypatch.setattr(G, "_away_replies", lambda agent, start, **_k: asked.append((agent, start)) or {
        "ok": True, "count": 1, "partial": False,
        "replies": [{"ts": "2026-12-02T21:10:00Z", "text": "Live: https://example.test/x"}]})
    status, body = _call(box, "GET", "/away", params={"agent": "gm", "since": "2026-12-02T21:00:00Z"})
    assert status == 200 and asked == [("gm", AW.epoch("2026-12-02T21:00:00Z"))]
    assert body["replies"] == [{"ts": "2026-12-02T21:10:00Z", "one_line": "Live: https://example.test/x"}]
    assert body["deliverables"] == [{"title": "example.test/x", "url": "https://example.test/x"}]
    assert body["in_short"] == "Since you last looked: 1 answer and 1 link."


def test_the_replies_fetch_asks_the_api_on_loopback_and_survives_it_being_down(monkeypatch):
    seen = []

    class _R:
        def __init__(self, b): self.b = b
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def read(self): return self.b
    import urllib.request
    monkeypatch.setattr(urllib.request, "urlopen", lambda url, timeout: seen.append((url, timeout)) or _R(
        b'{"ok": true, "replies": [], "count": 0, "partial": false}'))
    assert G._away_replies("gm", 0.0)["ok"] is True
    assert seen == [(f"{G.API_URL}/api/agents/gm/replies?since=1970-01-01T00%3A00%3A00Z", 2)]
    monkeypatch.setattr(urllib.request, "urlopen", lambda url, timeout: (_ for _ in ()).throw(OSError("down")))
    assert G._away_replies("gm", 0.0) is None


def test_the_replies_reads_of_one_away_share_a_budget_not_two_seconds_each(monkeypatch):
    """gm msg_440adb90 (12-04): a cold chat parse took ~4 s on a busy API; a 2 s cap per read said "couldn't read".
    Each read gets what is left of one budget, and none starts with too little left."""
    import time as _time
    seen = []
    monkeypatch.setattr(G, "_away_replies", lambda agent, start, timeout: seen.append(round(timeout)) or {"ok": True})
    fn = G._away_replies_within(_time.monotonic() + G.AWAY_REPLIES_BUDGET_S)
    assert fn("gm", 0.0) == {"ok": True} and seen == [7]
    assert G.AWAY_REPLIES_BUDGET_S > 4 > G.AWAY_REPLIES_TIMEOUT_S
    spent = G._away_replies_within(_time.monotonic() + G.AWAY_REPLIES_MIN_S / 2)
    assert spent("gm", 0.0) is None and seen == [7]


def test_an_unread_or_partial_replies_read_logs_one_line_that_names_itself(monkeypatch, caplog):
    """gm msg_0f4d1e76: agent, since, which read, elapsed; a whole read logs nothing."""
    import logging
    import time as _time
    answers = iter([None, {"ok": True, "partial": True}, {"ok": True, "partial": False}])
    monkeypatch.setattr(G, "_away_replies", lambda agent, start, timeout: next(answers))
    fn = G._away_replies_within(_time.monotonic() + G.AWAY_REPLIES_BUDGET_S, since=100.0)
    with caplog.at_level(logging.WARNING, logger="watch_gateway"):
        fn("pm-x", 100.0); fn("pm-x", 50.0); fn("pm-x", 100.0)
    lines = [r.getMessage() for r in caplog.records if r.name == "watch_gateway"]
    assert len(lines) == 2
    assert lines[0].startswith("away replies unread: agent=pm-x since=1970-01-01T00:01:40Z read=1(look) elapsed=")
    assert lines[1].startswith("away replies partial: agent=pm-x since=1970-01-01T00:00:50Z read=2(action) elapsed=")


# ---- the Now tray (contract now-tray v1..v1.4, step 1) ----------------------------------------------------------

TRAY_READS = [("GET", "/away/tray"), ("GET", "/away/look"), ("POST", "/away/look"),
              ("GET", "/away/tray/person/{person_id}"), ("GET", "/away/tray/backlog")]


def _stuck_card(agent="dev", question="Ship the tray?"):
    """A card an agent is stopped on under the tray's card rule: a human_task that blocks something."""
    from scripts.approval_schema import ApprovalStore
    s = ApprovalStore(); s.migrate()
    return s.create(from_agent=agent, question=question, worker_kind="pane", kind="human_task",
                    blocks_what="the release")


def _read_only(box):
    return DeviceStore(box["data"] / "state" / "devices").mint("Watch", ["read"])[1]


def test_the_tray_routes_declare_their_scopes_and_refuse_anonymous(box):
    for route in TRAY_READS + [("POST", "/away/tray/act")]:
        assert G.ROUTE_SCOPES[route] == "read", route
    for method, path in (("GET", "/away/tray"), ("GET", "/away/look"), ("POST", "/away/look"),
                         ("POST", "/away/tray/act"), ("GET", "/away/tray/person/p_ana"), ("GET", "/away/tray/backlog")):
        assert _call(box, method, path, token=None, body={} if method == "POST" else None)[0] == 401, path


def test_get_away_tray_is_the_tray_object_and_get_away_carries_the_same(box):
    rid = _stuck_card()
    status, t = _call(box, "GET", "/away/tray", token="dev")
    assert status == 200 and t["ok"] and t["version"] == 1 and t["scope"] == {"agent": None}
    assert [i["id"] for i in t["items"]] == [f"card:{rid}"] and t["count"] == 1 and t["state_hint"] == "small"
    status, card = _call(box, "GET", "/away", token="dev")
    assert status == 200 and [i["id"] for i in card["tray"]["items"]] == [f"card:{rid}"]
    assert set(card["tray"]) == set(t) - {"ok"}


def test_the_look_device_comes_from_the_token_never_the_body(box):
    status, got = _call(box, "POST", "/away/look", token="dev", body={"reason": "foreground", "device": "evil:Fake"},
                        headers={"X-Surface": "phone"})
    assert status == 200 and got["device"] == f"{box['dev_id']}:iPad" and got["last_look"]
    assert _call(box, "GET", "/away/look", token="dev")[1]["device"] == f"{box['dev_id']}:iPad"
    stored = json.loads((box["data"] / "state" / "away-look.json").read_text())["operator"]
    assert stored["device"] == f"{box['dev_id']}:iPad" and stored["surface"] == "phone" and "evil" not in json.dumps(stored)
    status, got = _call(box, "POST", "/away/look", body={"device": "42:My Phone"})     # fleet bearer: no device
    assert status == 200 and got["device"] is None
    assert _call(box, "POST", "/away/look", body={"reason": "peek"})[0] == 400


def test_a_look_from_any_device_opens_and_closes_the_one_return(box, monkeypatch):
    import away as AW
    monkeypatch.setattr(AW, "min_away_s", lambda: 0)
    _call(box, "POST", "/away/look", token="dev", body={"reason": "close"})
    _call(box, "POST", "/away/look", body={"reason": "foreground"})                 # the web, later
    t = _call(box, "GET", "/away/tray", token="dev")[1]
    assert t["returning"] is True and t["return"]["id"]
    _call(box, "POST", "/away/look", token="dev", body={"reason": "send"})
    ret = json.loads((box["data"] / "state" / "away-return.json").read_text())["operator"]
    assert ret["id"] == t["return"]["id"] and ret["closed_at"]


def test_an_act_hides_the_item_on_every_device_and_in_every_scope(box):
    rid = _stuck_card()
    iid = f"card:{rid}"
    assert iid in [i["id"] for i in _call(box, "GET", "/away/tray", token="dev")[1]["items"]]
    status, got = _call(box, "POST", "/away/tray/act", token="dev", body={"item_id": iid, "action": "dismiss"})
    assert status == 200 and got == {"ok": True, "item_id": iid, "state": "dismissed"}
    for token in ("dev", "fleet"):
        assert _call(box, "GET", "/away/tray", token=token)[1]["items"] == []
    assert _call(box, "GET", "/away/tray", params={"agent": "dev"})[1]["items"] == []
    acts = json.loads((box["data"] / "state" / "away-tray-acts.json").read_text())
    assert acts[iid]["device"] == f"{box['dev_id']}:iPad"


def test_the_act_device_comes_from_the_token_never_the_body(box):
    iid = f"card:{_stuck_card()}"
    assert _call(box, "POST", "/away/tray/act", body={"item_id": iid, "action": "done", "device": "9:Forged"})[0] == 200
    acts = json.loads((box["data"] / "state" / "away-tray-acts.json").read_text())
    assert acts[iid]["device"] is None


def test_a_snooze_answers_its_end_and_a_bad_act_is_a_400(box):
    iid = f"card:{_stuck_card()}"
    status, got = _call(box, "POST", "/away/tray/act", body={"item_id": iid, "action": "snooze", "until": "1h"})
    assert status == 200 and got["state"] == "snoozed" and got["until"]
    for bad in ({"item_id": iid, "action": "explode"}, {"item_id": iid, "action": "snooze", "until": "whenever"},
                {"item_id": iid}):
        assert _call(box, "POST", "/away/tray/act", body=bad)[0] == 400, bad


def test_an_act_on_an_item_no_longer_in_the_tray_is_gone_and_writes_nothing(box):
    """review #1019 r1 #4 / r2 #1: the act store never fills with ids that are not there, yet an act on an item that
    just left (answered on another device) is not an error: 200 state "gone", drop it. A malformed id or an unknown
    type is a 404; a register row is taken though the tray does not list it."""
    status, got = _call(box, "POST", "/away/tray/act", token="dev", body={"item_id": "card:apr_nope", "action": "dismiss"})
    assert status == 200 and got == {"ok": True, "item_id": "card:apr_nope", "state": "gone"}
    assert not (box["data"] / "state" / "away-tray-acts.json").exists()
    for bad in ("../etc", "widget:x"):
        assert _call(box, "POST", "/away/tray/act", body={"item_id": bad, "action": "done"})[0] == 404, bad
    assert _call(box, "POST", "/away/tray/act", body={"item_id": "obligation:obl_9", "action": "done"})[0] == 200


def test_accept_offer_needs_message_a_read_only_device_can_still_dismiss(box):
    box["ro"] = _read_only(box)
    x, y = f"card:{_stuck_card()}", f"card:{_stuck_card('dev2', 'Other?')}"
    status, got = _call(box, "POST", "/away/tray/act", token="ro", body={"item_id": x, "action": "accept_offer"})
    assert status == 403 and got["needed_scope"] == "message"
    assert not (box["data"] / "state" / "away-tray-acts.json").exists()
    assert _call(box, "POST", "/away/tray/act", token="ro", body={"item_id": x, "action": "dismiss"})[0] == 200
    status, got = _call(box, "POST", "/away/tray/act", token="dev", body={"item_id": y, "action": "accept_offer"})
    assert status == 200 and got["state"] == "accepted"


def test_the_agent_scope_and_its_refusals(box):
    mine, theirs = _stuck_card("dev"), _stuck_card("other", "Other thing?")
    t = _call(box, "GET", "/away/tray", params={"agent": "dev-g4"})[1]
    assert t["scope"] == {"agent": "dev"} and [i["id"] for i in t["items"]] == [f"card:{mine}"]
    assert f"card:{theirs}" in [i["id"] for i in _call(box, "GET", "/away/tray")[1]["items"]]
    for bad in ("../x", "-lead", "a b"):
        assert _call(box, "GET", "/away/tray", params={"agent": bad})[0] == 400, bad


def test_the_person_list_and_the_backlog(box):
    status, got = _call(box, "GET", "/away/tray/person/p_ana")
    assert status == 200 and got == {"ok": True, "person_id": "p_ana", "count": 0, "items": []}
    assert _call(box, "GET", "/away/tray/person/-x")[0] == 400
    status, got = _call(box, "GET", "/away/tray/backlog", params={"offset": "0", "limit": "5"})
    assert status == 200 and got["groups"] == [] and got["total"] == 0
    assert _call(box, "GET", "/away/tray/backlog", params={"limit": "500"})[0] == 400


def test_a_fleet_read_keeps_the_fingerprint_and_agents_and_events_carry_it(box, monkeypatch):
    rid = _stuck_card()
    _call(box, "GET", "/away/tray", params={"agent": "other"})             # a scoped read keeps no fingerprint
    assert G._tray_fp["fp"] is None
    _call(box, "GET", "/away/tray")
    fp = G._tray_fp["fp"]
    assert (fp["version"], fp["top_id"], fp["count"]) == (1, f"card:{rid}", 1) and fp["changed_at"]
    monkeypatch.setattr(G, "overlay_hook_events", lambda rows, *a, **k: rows)
    monkeypatch.setitem(G._tray_fp, "at", 1e18)                              # fresh: no background peek here
    assert _call(box, "GET", "/agents")[1]["tray"] == fp

    async def first_event():
        async with TestClient(TestServer(G.build_app())) as c:
            r = await c.get("/events", headers={"Authorization": f"Bearer {FLEET}"})
            line = await asyncio.wait_for(r.content.readline(), 5)
            r.close()
            return json.loads(line.decode()[len("data: "):])
    assert asyncio.run(first_event())["tray"] == fp


def test_changed_at_moves_only_when_the_top_or_the_count_does(box):
    _stuck_card()
    _call(box, "GET", "/away/tray")
    first = dict(G._tray_fp["fp"])
    import time as _time
    _time.sleep(0.01)
    _call(box, "GET", "/away/tray")
    assert G._tray_fp["fp"] == first
    rid2 = _stuck_card("dev2", "Second?")
    _call(box, "GET", "/away/tray")
    assert G._tray_fp["fp"]["count"] == 2 and G._tray_fp["fp"]["changed_at"] >= first["changed_at"]
    assert rid2


def test_the_background_peek_builds_the_fingerprint_and_opens_no_return(box, monkeypatch):
    import away as AW
    monkeypatch.setattr(AW, "min_away_s", lambda: 0)
    monkeypatch.setenv("ORCHESTRA_TRAY_FP_BACKGROUND", "1")
    _call(box, "POST", "/away/look", body={"reason": "close"})
    rid = _stuck_card()
    G._tray_fp_refresh()
    assert G._tray_fp["fp"]["top_id"] == f"card:{rid}" and G._tray_fp["refreshing"] is False
    assert not (box["data"] / "state" / "away-return.json").exists()


def test_an_act_or_a_look_asks_for_a_fresh_fingerprint(box):
    G._tray_fp["at"] = 123.0
    _call(box, "POST", "/away/tray/act", body={"item_id": f"card:{_stuck_card()}", "action": "dismiss"})
    assert G._tray_fp["at"] == 0.0
    G._tray_fp["at"] = 123.0
    _call(box, "POST", "/away/look", body={"reason": "tray_open"})
    assert G._tray_fp["at"] == 0.0


# ---- round 2 (review #1019 r1, gm msg_c66596c5) -------------------------------------------------------------------

def test_a_tray_that_fails_is_null_and_the_away_card_is_still_served(box, monkeypatch):
    import away as AW

    def boom(*a, **k):
        raise RuntimeError("tray broke")
    monkeypatch.setattr(AW, "tray", boom)
    status, card = _call(box, "GET", "/away")
    assert status == 200 and card["ok"] and card["tray"] is None and "anchor" in card
    assert _call(box, "GET", "/away/tray")[0] == 500               # its own route still says it failed


def test_the_tray_reuses_the_cards_replies_read_and_the_peek_never_reads(box, monkeypatch):
    import away as AW
    monkeypatch.setattr(AW, "min_away_s", lambda: 0)
    monkeypatch.setattr(G, "verified_inject", lambda s, t, f=False, source="mail", **k: (True, {"verified": True}))
    assert _call(box, "POST", "/agent-message", token="dev", body={"session": "gm", "text": "build it"})[0] == 200
    asked = []
    monkeypatch.setattr(G, "_away_replies", lambda agent, start, **_k: asked.append((agent, int(start))) or {
        "ok": True, "count": 1, "partial": False, "replies": [
            {"ts": "2099-01-01T00:00:00Z", "text": "On it.\n\n⤷ continuing", "turn": 1, "opener": "person"}]})
    status, card = _call(box, "GET", "/away", params={"agent": "gm"})
    assert status == 200 and len(asked) == 1, asked                # one read, the card's; the tray took it from the cache
    assert [i["type"] for i in card["tray"]["items"]] == ["in_motion"]
    assert card["tray"]["items"][0]["progress"]["line"] == "On it."
    for k, (t, b) in list(G._away_replies_cache.items()):         # long expired for a tray read: the peek keeps it
        G._away_replies_cache[k] = (t - 3600, b)                   # (an expired entry must not flip the fingerprint)
    G._tray_fp_refresh()
    assert len(asked) == 1 and G._tray_fp["fp"]["top_id"] == card["tray"]["items"][0]["id"]


def test_the_peek_runs_only_while_someone_listens(box, monkeypatch):
    monkeypatch.setenv("ORCHESTRA_TRAY_FP_BACKGROUND", "1")
    monkeypatch.setattr(G, "overlay_hook_events", lambda rows, *a, **k: rows)
    _call(box, "GET", "/agents")                                   # the API's plain poll: nobody listens
    assert G._tray_fp["peek_at"] == 0.0 and G._tray_fp["fp"] is None
    _call(box, "GET", "/agents", headers={"X-Tray-Listeners": "1"})   # the status stream has clients
    assert G._tray_fp["peek_at"] > 0.0
    first = G._tray_fp["peek_at"]
    G._tray_fp_stale()
    _call(box, "GET", "/agents", headers={"X-Tray-Listeners": "1"})   # asked again at once: the min gap holds
    assert G._tray_fp["peek_at"] == first


def test_an_open_events_stream_is_a_listener_until_it_closes(box, monkeypatch):
    seen = []

    async def go():
        async with TestClient(TestServer(G.build_app())) as c:
            r = await c.get("/events", headers={"Authorization": f"Bearer {FLEET}"})
            await asyncio.wait_for(r.content.readline(), 5)
            seen.append((G._events_listeners["n"], G._tray_has_listeners()))
            r.close()
        seen.append(G._events_listeners["n"])
    asyncio.run(go())
    assert seen == [(1, True), 0] and G._tray_has_listeners() is False


def test_each_sweep_notes_down_episodes_only_when_asked(box, monkeypatch):
    rows = [{"id": "gm", "state": "working"}, {"id": "dev", "state": "crashed"}]
    monkeypatch.setattr(G, "compute_agents", lambda: rows)
    monkeypatch.setitem(G._agents_cache, "refreshing", True)
    G._refresh_agents_cache()                                      # conftest: off
    assert not (box["data"] / "state" / "away-down.json").exists()
    monkeypatch.setenv("ORCHESTRA_TRAY_DOWN_NOTES", "1")
    G._refresh_agents_cache()
    eps = json.loads((box["data"] / "state" / "away-down.json").read_text())["episodes"]
    assert [(e["seat"], e["until"]) for e in eps] == [("dev", None)]


def test_why_lines_past_today_carry_his_zone_label(box):
    from scripts.approval_schema import ApprovalStore
    s = ApprovalStore(); s.migrate()
    rid = s.create(from_agent="dev", question="Old question?", worker_kind="pane", kind="human_task",
                   blocks_what="the release")
    con = __import__("sqlite3").connect(box["data"] / "state" / "tasks.db")
    con.execute("UPDATE approval_requests SET created_at='2020-01-06 15:00:00' WHERE id=?", (rid,))
    con.commit(); con.close()
    [it] = _call(box, "GET", "/away/tray")[1]["items"]
    assert it["why"] == "dev is waiting on you · waiting since Mon 06 Jan 10:00 ZT"


def test_the_sweep_never_waits_on_the_tray_lock(box, monkeypatch):
    """review #1019 r2: the fleet's liveness refresh must not hang behind a tray writer; a held lock skips the note."""
    import threading
    import away as AW
    monkeypatch.setenv("ORCHESTRA_TRAY_DOWN_NOTES", "1")
    with AW._TrayLock(box["data"]):
        th = threading.Thread(target=G._tray_note_down, args=([{"id": "dev", "state": "crashed"}],))
        th.start(); th.join(5)
        assert not th.is_alive()
    assert not (box["data"] / "state" / "away-down.json").exists()


def test_an_expired_cache_entry_never_flips_the_fingerprint(box, monkeypatch):
    """review #1019 r2: the peek keeps the last good read; with it, a seat that answered is not in motion."""
    import away as AW
    monkeypatch.setattr(AW, "min_away_s", lambda: 10 ** 9)
    monkeypatch.setattr(G, "verified_inject", lambda s, t, f=False, source="mail", **k: (True, {"verified": True}))
    _call(box, "POST", "/agent-message", token="dev", body={"session": "gm", "text": "build it"})
    monkeypatch.setattr(G, "_away_replies", lambda agent, start, **_k: {
        "ok": True, "count": 1, "partial": False,
        "replies": [{"ts": "2099-01-01T00:00:00Z", "text": "Built: 3 routes", "turn": 1, "opener": "person"}]})
    assert _call(box, "GET", "/away/tray")[1]["count"] == 0          # answered, gm still working: nothing in motion
    assert G._tray_fp["fp"]["count"] == 0
    for k, (t, b) in list(G._away_replies_cache.items()):
        G._away_replies_cache[k] = (t - 24 * 3600, b)                # a day old
    G._tray_fp_refresh()
    assert G._tray_fp["fp"]["count"] == 0


def test_a_fold_dismissed_through_the_gateway_sticks_to_each_seat(box, monkeypatch):
    import time as _time
    import away as AW
    monkeypatch.setattr(AW, "min_away_s", lambda: 60)
    now = _time.time()
    look = box["data"] / "state" / "away-look.json"
    look.write_text(json.dumps({"operator": {"last_look": AW.iso(now - 7200), "device": None}}))
    eps = [{"seat": s, "since": AW.iso(now - 3000 + n), "until": None} for n, s in enumerate(("a1", "a2", "a3"))]
    (box["data"] / "state" / "away-down.json").write_text(json.dumps({"episodes": eps}))
    monkeypatch.setitem(G._agents_cache, "data", [{"id": s, "state": "crashed"} for s in ("a1", "a2", "a3", "a4")])
    [fold] = [i["id"] for i in _call(box, "GET", "/away/tray")[1]["items"]]
    assert _call(box, "POST", "/away/tray/act", body={"item_id": fold, "action": "dismiss"})[1]["state"] == "dismissed"
    eps.append({"seat": "a4", "since": AW.iso(now - 30), "until": None})
    (box["data"] / "state" / "away-down.json").write_text(json.dumps({"episodes": eps}))
    assert [i["title"] for i in _call(box, "GET", "/away/tray")[1]["items"]] == ["a4 is down"]


def test_a_big_pending_set_serves_at_most_five_card_items_and_one_fold(box, monkeypatch):
    """gm 12-31: 200+ pending cards from idle seats were 200+ tray items; now at most 5 cards, the rest in ONE
    card_fold item that the badge does not count while real items exist."""
    from scripts.approval_schema import ApprovalStore
    s = ApprovalStore(); s.migrate()
    monkeypatch.setitem(G._agents_cache, "data", [{"id": f"s{n}", "state": "idle"} for n in range(6)])
    for n in range(60):
        s.create(from_agent=f"s{n % 6}", question=f"Plain question {n}?", worker_kind="pane")
    for n in range(40):
        s.create(from_agent=f"s{n % 6}", question=f"Card menu {n}?", worker_kind="node", kind="menu",
                 op_key=f"menu-{n}", menu={"question": "Pick", "options": [{"n": "1", "label": "Yes"}]})
    for n in range(8):
        _stuck_card(agent=f"s{n % 6}", question=f"Blocked {n}?")
    status, t = _call(box, "GET", "/away/tray", token="dev")
    cards = [i for i in t["items"] if i["type"] == "card"]
    folds = [i for i in t["items"] if i["type"] == "card_fold"]
    assert status == 200 and len(cards) == 5 and {c["score_parts"]["rule"] for c in cards} == {"stuck"}
    assert len(folds) == 1 and folds[0]["id"] == "card_fold:waiting" and t["items"][-1] == folds[0]
    assert folds[0]["title"] == "Cards waiting (103)" and folds[0]["more"] == {"total": 103}
    assert folds[0]["card_fold"] == {"total": 103}
    assert t["count"] == 5 and G._tray_fp["fp"]["count"] == 5 and G._tray_fp["fp"]["card_fold"] == 103


# ---- round 2 of #1023 (review r1) ----------------------------------------------------------------------------------

def test_the_peek_after_a_real_read_agrees_on_a_partial_read_and_a_cold_replies_cache(box, monkeypatch):
    """HIGH: a real tray read's card-rule evidence (here from a PARTIAL read, which the replies cache never keeps) is
    what the peek uses; with the replies cache cold and every read missing, the peek serves the same count, top and
    fold, changed_at does not move, and the peek reads no chat."""
    import away as AW
    from scripts.approval_schema import ApprovalStore
    s = ApprovalStore(); s.migrate()
    monkeypatch.setitem(G._agents_cache, "data", [{"id": "dev", "state": "idle"}])
    rid = s.create(from_agent="dev", question="Pick a name?", worker_kind="pane")
    s.create(from_agent="dev", question="Another one?", worker_kind="pane")
    short = AW.card_short_id(rid)
    assert short, rid
    monkeypatch.setattr(G, "_away_replies", lambda agent, start, **_k: {
        "ok": True, "count": 1, "partial": True,
        "replies": [{"ts": AW.iso(__import__("time").time() - 30), "text": f"Filed {short}; waiting on it.",
                     "turn": 3, "opener": "agent"}]})
    status, t = _call(box, "GET", "/away/tray")
    assert status == 200 and [i["score_parts"]["rule"] for i in t["items"] if i["type"] == "card"] == ["waiting_seat"]
    first = dict(G._tray_fp["fp"])
    assert (first["top_id"], first["count"], first["card_fold"]) == (f"card:{rid}", 1, 1)
    asked = []
    monkeypatch.setattr(G, "_away_replies", lambda agent, start, **_k: asked.append(agent))
    G._away_replies_cache.clear()
    G._tray_fp_refresh()
    assert G._tray_fp["fp"] == first and asked == []


def test_a_change_of_the_fold_number_alone_moves_the_fingerprint(box, monkeypatch):
    """LOW: "Cards waiting (N)" is off the badge count, but its number is in the fingerprint, so clients refetch."""
    from scripts.approval_schema import ApprovalStore
    s = ApprovalStore(); s.migrate()
    monkeypatch.setitem(G._agents_cache, "data", [{"id": "dev", "state": "working"}])
    rid = _stuck_card()
    s.create(from_agent="dev", question="Plain 1?", worker_kind="pane")
    _call(box, "GET", "/away/tray")
    first = dict(G._tray_fp["fp"])
    assert (first["top_id"], first["count"], first["card_fold"]) == (f"card:{rid}", 1, 1)
    s.create(from_agent="dev", question="Plain 2?", worker_kind="pane")
    _call(box, "GET", "/away/tray")
    fp = G._tray_fp["fp"]
    assert (fp["top_id"], fp["count"], fp["card_fold"]) == (f"card:{rid}", 1, 2) and fp != first
    assert G._tray_key(fp) != G._tray_key(first)


def test_the_peek_never_feeds_an_older_cached_body_into_the_card_evidence(box, monkeypatch):
    """HIGH, second layer: the peek takes replies from the cache however old; if it refreshed the card evidence from
    them, an older whole body would undo a newer partial read and the fingerprint would flap back. It never does."""
    import away as AW
    import time as _time
    from scripts.approval_schema import ApprovalStore
    monkeypatch.setattr(AW, "CARD_CHAT_FRESH_S", 0)                  # every real read reads again
    s = ApprovalStore(); s.migrate()
    monkeypatch.setitem(G._agents_cache, "data", [{"id": "dev", "state": "idle"}])
    rid = s.create(from_agent="dev", question="Pick a name?", worker_kind="pane")
    short = AW.card_short_id(rid)

    def body(text, partial):
        return {"ok": True, "count": 1, "partial": partial,
                "replies": [{"ts": AW.iso(_time.time() - 30), "text": text, "turn": 3, "opener": "agent"}]}
    monkeypatch.setattr(G, "_away_replies", lambda agent, start, **_k: body(f"Filed {short}; waiting.", False))
    first = _call(box, "GET", "/away/tray")[1]
    assert first["items"][0]["id"] == f"card:{rid}"                  # whole read: cached, names the card
    for k, (t, b) in list(G._away_replies_cache.items()):             # past the tray's 30 s, kept for the peek
        G._away_replies_cache[k] = (t - 60, b)
    monkeypatch.setattr(G, "_away_replies", lambda agent, start, **_k: body("Moved on to the docs.", True))
    _call(box, "GET", "/away/tray")                                   # newer partial read: its last turn names nothing
    after = dict(G._tray_fp["fp"])
    assert (after["top_id"], after["card_fold"]) == ("card_fold:waiting", 1)   # the fold alone (it counts alone)
    G._tray_fp_refresh()
    assert G._tray_fp["fp"] == after
