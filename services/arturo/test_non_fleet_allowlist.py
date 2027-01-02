"""Non-fleet turns run a fail-closed tool allowlist (orchestraos-builder review of #278, G1), and the
onboarding's consent is the server's record, not the brain's (M1, M2, S1, S3, S4).

"fleet" is the gateway's own stamp for the gateway bearer: the dashboard's Arturo chat. Every other
turn is non-fleet: a paired device's ("device:<id>"), and every turn with no record or no stamp at all
(voice through /v1/chat/completions, /ptt, a raw loopback call). A non-fleet turn may only run reads that
touch no file, run no shell and change nothing.
"""
import json
import re
import time
from pathlib import Path

import pytest

from services.arturo import onboarding as onb
from services.arturo import operator_store as ops
from services.arturo.test_text_turn_brain import P  # noqa: F401 — the shared fixture (ARTURO_STATE in tmp)

_SRC = (Path(__file__).parent / "arturo-proxy.py").read_text()
# Every tool the model can name (TOOLS, the dispatcher's) and every name execute_tool dispatches on.
ALL_TOOLS = sorted(set(re.findall(r'"name": "([a-z_]+)"', _SRC)) | set(re.findall(r'name == "([a-z_]+)"', _SRC)))
NON_FLEET = [None, {"principal": "device:dev_voice"}, {"principal": ""}, {"principal": "FLEET"},
             {"principal": None}]
ALLOWED = {"knowledge", "list_agents", "query_roadmap", "read_agent_conversation", "ask_choices",
           "agent_message"}


def _record(P, cid=None, step=None, principal=None, text=None):
    return P._begin_team_turn(cid, step, principal, text)


def _as(P, turn):
    if turn is None:
        return None
    rec = _record(P, principal=turn.get("principal"))
    return P._TEAM_TURN.set(rec)


@pytest.fixture()
def tripwires(P, monkeypatch):
    """Anything that would run a shell, a seat or a Mac command fails the test if reached."""
    hit = []

    def trip(*a, **k):
        hit.append(a)
        raise AssertionError(f"reached a side effect: {a[:1]}")
    for name in ("run_local", "_run_on_machine", "ssh_mac", "_run_commission"):
        monkeypatch.setattr(P, name, trip, raising=False)
    return hit


def test_the_tool_list_is_found():
    for name in ("run_command", "read_file", "spawn_agent", "pair_device", "async_task", "gm_command", "knowledge"):
        assert name in ALL_TOOLS


def test_client_briefing_is_fleet_only(P):
    """Audit 2 P0 (ARTURO-V3 P0.1, R18): client_briefing reads a client's records (knowledge, messages, roadmap), so an
    unverified caller (a voice line with no record, a raw loopback call) never gets it. Refusal by effect is in
    test_a_non_fleet_turn_never_reaches_a_tool_off_the_list."""
    assert "client_briefing" not in P._NON_FLEET_ALLOWED


def test_the_allowlist_is_exactly_this(P):
    # adding a tool here is a deliberate, reviewed act; a new tool is refused until then
    assert P._NON_FLEET_ALLOWED == frozenset(ALLOWED)


@pytest.mark.parametrize("turn", NON_FLEET, ids=["no-record", "device", "empty", "FLEET", "none"])
@pytest.mark.parametrize("name", [n for n in ALL_TOOLS if n not in ALLOWED] + ["a_tool_added_later"])
def test_a_non_fleet_turn_never_reaches_a_tool_off_the_list(P, tripwires, name, turn):
    bucket = []
    btok = P._TOOLS_THIS_TURN.set(bucket)
    tok = _as(P, turn)
    try:
        out = P.execute_tool(name, {"command": "id", "path": "/etc/hostname", "device": "iPhone"})
    finally:
        if tok is not None:
            P._TEAM_TURN.reset(tok)
        P._TOOLS_THIS_TURN.reset(btok)
    assert out.startswith("NOT RUN") and name in out
    assert bucket == [] and tripwires == []          # refused before the dispatch, by effect


@pytest.mark.parametrize("turn", NON_FLEET, ids=["no-record", "device", "empty", "FLEET", "none"])
@pytest.mark.parametrize("name", sorted(ALLOWED))
def test_a_non_fleet_turn_keeps_the_reads(P, name, turn):
    rec = None if turn is None else _record(P, principal=turn.get("principal"))
    assert P._non_fleet_refusal(name, rec) is None


@pytest.mark.parametrize("name", ALL_TOOLS + ["a_tool_added_later"])
def test_a_fleet_turn_is_unchanged(P, name):
    assert P._non_fleet_refusal(name, _record(P, principal="fleet")) is None


def test_a_fleet_turn_still_runs_a_command_by_effect(P, monkeypatch):
    ran = []
    monkeypatch.setattr(P, "run_local", lambda cmd, timeout=15, **_k: (ran.append(cmd), (True, "ok"))[1])
    tok = P._TEAM_TURN.set(_record(P, principal="fleet"))
    try:
        out = P.execute_tool("run_command", {"command": "echo hi"})
    finally:
        P._TEAM_TURN.reset(tok)
    assert ran == ["echo hi"] and out.startswith("Command output")


# ---- each way in -----------------------------------------------------------------------------------
def _text_running(P, monkeypatch, path, headers):
    ran, results = [], []
    monkeypatch.setattr(P, "run_local", lambda cmd, timeout=15, **_k: (ran.append(cmd), (True, "ok"))[1])
    monkeypatch.setattr(P, "_brain_reply", lambda m, c: (
        results.append(P.execute_tool("run_command", {"command": "cat /etc/hostname"})), ("ok", ["run_command"], []))[1])
    with P.app.test_client() as c:
        r = c.post(path, json={"text": "what is the hostname", "conversation_id": "web_g1"}, headers=headers)
        r.get_data()                                   # a stream runs its turn as it is read
    return ran, results


@pytest.mark.parametrize("path", ["/text", "/text/stream"])
@pytest.mark.parametrize("headers", [{}, {"X-Arturo-Principal": "device:dev_voice"}, {"X-Arturo-Principal": "Fleet"}],
                         ids=["raw-loopback", "device", "wrong-case"])
def test_a_text_turn_that_is_not_fleet_runs_no_command(P, monkeypatch, path, headers):
    ran, results = _text_running(P, monkeypatch, path, headers)
    assert ran == [] and results and results[0].startswith("NOT RUN")


@pytest.mark.parametrize("path", ["/text", "/text/stream"])
def test_the_dashboards_text_turn_still_runs_it(P, monkeypatch, path, fleet_stamp):
    ran, results = _text_running(P, monkeypatch, path, fleet_stamp(P))
    assert ran == ["cat /etc/hostname"]


def test_voice_has_no_turn_record_so_it_is_non_fleet(P, tripwires):
    # /v1/chat/completions and /ptt never make a turn record: the gate sees None
    assert P._TEAM_TURN.get() is None
    assert P.execute_tool("run_command", {"command": "id"}).startswith("NOT RUN") and tripwires == []


def _wait_for(pred, s=5.0):
    end = time.time() + s
    while time.time() < end:
        if pred():
            return True
        time.sleep(0.02)
    return False


def test_a_fleet_turns_background_task_keeps_the_principal(P, monkeypatch):
    # async_task runs on a fresh thread; without the turn's context it would be a non-fleet turn
    ran, delivered = [], []
    monkeypatch.setattr(P, "run_local", lambda cmd, timeout=15, **_k: (ran.append(cmd), (True, "ok"))[1])
    monkeypatch.setattr(P._TG_OUTBOX, "allow", lambda text, now=None: (delivered.append(text), (False, "test"))[1])
    tok = P._TEAM_TURN.set(_record(P, principal="fleet"))
    try:
        P.execute_tool("async_task", {"tool_name": "run_command", "tool_args": {"command": "uptime"}, "summary": "s"})
    finally:
        P._TEAM_TURN.reset(tok)
    assert _wait_for(lambda: delivered)
    assert ran == ["uptime"] and "NOT RUN" not in delivered[0]


def test_a_non_fleet_turn_cannot_reach_the_background_either(P, tripwires):
    tok = P._TEAM_TURN.set(_record(P, principal="device:dev_voice"))
    try:
        out = P.execute_tool("async_task", {"tool_name": "run_command", "tool_args": {"command": "id"}, "summary": "s"})
    finally:
        P._TEAM_TURN.reset(tok)
    assert out.startswith("NOT RUN") and tripwires == []


# ---- M1: the starter-team offer is the onboarding's; a devices card is any dashboard turn's ---------------
@pytest.mark.parametrize("purpose", ["starter_team"])
def test_off_the_onboarding_a_purpose_card_is_a_plain_card(P, monkeypatch, purpose):
    monkeypatch.setattr(P, "starter_team_state", lambda seen=None: {"state": "absent"})
    P._TEAM_OFFERS.clear(); P._DEVICE_CARDS.clear()
    tok = P._TEAM_TURN.set(_record(P, "web_m1", None, "fleet"))
    try:
        out = P.execute_tool("ask_choices", {"options": ["Set it up", "Not now"], "purpose": purpose})
        card = P._TEAM_TURN.get()["choices"]
    finally:
        P._TEAM_TURN.reset(tok)
    assert card["purpose"] == "other" and "note" not in card and "plain card" in out
    assert "web_m1" not in P._TEAM_OFFERS and "web_m1" not in P._DEVICE_CARDS
    # so the next turn is no consent: create_starter_team is refused there
    nxt = _record(P, "web_m1", None, "fleet")
    assert nxt["offered"] is False and nxt["devices_answer"] is False


def test_on_the_onboarding_the_offer_is_recorded(P, monkeypatch):
    monkeypatch.setattr(P, "starter_team_state", lambda seen=None: {"state": "absent"})
    P._TEAM_OFFERS.clear()
    tok = P._TEAM_TURN.set(_record(P, "web_m1b", "onboarding", "fleet"))
    try:
        P.execute_tool("ask_choices", {"options": ["Set it up", "Not now"], "purpose": "starter_team"})
    finally:
        P._TEAM_TURN.reset(tok)
    assert _record(P, "web_m1b", "onboarding", "fleet")["offered"] is True


def test_stale_offers_and_device_cards_are_swept(P):
    P._TEAM_OFFERS.clear(); P._DEVICE_CARDS.clear()
    old = time.time() - P._TEAM_OFFER_TTL_S - 1
    P._TEAM_OFFERS["web_old"] = (old, "fleet")
    P._DEVICE_CARDS["web_old2"] = (old, ("iPhone",), "fleet")
    _record(P, "web_any", "onboarding", "fleet")
    assert P._TEAM_OFFERS == {} and P._DEVICE_CARDS == {}


# ---- M2: pairing needs the operator's answer to a devices card ---------------------------------------
@pytest.fixture()
def pairing(P, tmp_path, monkeypatch):
    monkeypatch.setattr(P, "ORCHESTRA_DIR", tmp_path / "data")
    monkeypatch.setenv("ORCHESTRA_PUBLIC_URL", "https://box.example.ts.net:8443")
    from scripts.device_tokens import DeviceStore
    return DeviceStore(tmp_path / "data" / "state" / "devices")


def _on(P, cid, step, tool, args, text=None):
    tok = P._TEAM_TURN.set(_record(P, cid, step, "fleet", text))
    try:
        return P.execute_tool(tool, args), P._TEAM_TURN.get()
    finally:
        P._TEAM_TURN.reset(tok)


def test_a_devices_fact_the_brain_wrote_is_not_consent(P, pairing):
    ops.set_fact(P.ARTURO_STATE, "devices", "iPhone, Mac")
    out, turn = _on(P, "web_m2", "onboarding", "pair_device", {"device": "iPhone"})
    assert out.startswith("NOT PAIRED") and turn["pair_card"] is None and pairing.list() == []


def test_writing_the_fact_and_pairing_in_one_turn_is_not_consent(P, pairing):
    tok = P._TEAM_TURN.set(_record(P, "web_m2b", "onboarding", "fleet"))
    try:
        P.execute_tool("set_operator_fact", {"field": "devices", "value": "iPhone"})
        out = P.execute_tool("pair_device", {"device": "iPhone"})
    finally:
        P._TEAM_TURN.reset(tok)
    assert out.startswith("NOT PAIRED") and pairing.list() == []


def test_the_answer_to_a_devices_card_is_consent_for_what_was_on_it(P, pairing):
    _on(P, "web_m2c", "onboarding", "ask_choices",
        {"options": ["iPhone", "iPad", "None of these"], "multi": True, "purpose": "devices"})
    # the operator taps iPhone; the brain records more than they picked: only the tap counts
    _on(P, "web_m2c", "onboarding", "set_operator_fact", {"field": "devices", "value": "iPhone, iPad, Mac"},
        text="iPhone")
    assert P._answered_devices() == ["iPhone"]
    out, turn = _on(P, "web_m2c", "onboarding", "pair_device", {"device": "iPhone"})
    assert out.startswith("A pairing code") and turn["pair_card"]["code"].startswith("orc1_")
    out, _ = _on(P, "web_m2c", "onboarding", "pair_device", {"device": "Mac"})
    assert out.startswith("NOT PAIRED")


def test_a_devices_fact_on_a_turn_with_no_card_before_it_records_no_answer(P):
    _on(P, "web_m2d", "onboarding", "set_operator_fact", {"field": "devices", "value": "iPhone"})
    assert P._answered_devices() == []


# ---- S1: an expired, unredeemed Arturo code leaves nothing behind ------------------------------------
def _age(store_dir, device_id, by):
    p = Path(store_dir) / f"{device_id}.json"
    rec = json.loads(p.read_text())
    rec["created_at"] -= by
    p.write_text(json.dumps(rec))


def test_expired_unredeemed_arturo_devices_are_revoked(P, pairing, tmp_path):
    from scripts.pairing import PairingStore
    store = PairingStore(tmp_path / "data" / "state" / "pairing")
    ttl = store.ttl_s
    stale, _ = pairing.mint("iphone (arturo)", ["read"], minted_by="arturo-onboarding")
    fresh, _ = pairing.mint("ipad (arturo)", ["read"], minted_by="arturo-onboarding")
    used, _ = pairing.mint("mac (arturo)", ["read"], minted_by="arturo-onboarding")
    cli, _ = pairing.mint("my phone", ["read"])
    for d in (stale, used, cli):
        _age(pairing.dir, d, ttl + 5)
    pairing.touch(used)
    code = store.mint(base_url="https://b:8443", token="t")
    expired = store._path(code)
    body = json.loads(expired.read_text()); body["expires_at"] = time.time() - 1; expired.write_text(json.dumps(body))
    out, _ = _on(P, "web_s1", None, "check_paired", {"device_id": fresh})
    rows = {r["id"]: r for r in pairing.list()}
    assert rows[stale]["revoked_at"]
    assert not rows[fresh]["revoked_at"] and not rows[used]["revoked_at"] and not rows[cli]["revoked_at"]
    assert not expired.exists()
    assert out.startswith("Not yet")


def test_the_proxy_sweeps_at_startup():
    assert "sweep_unredeemed_pairings()" in _SRC.split('if __name__ == "__main__":')[1]


# ---- S3: guarantees #268 had, ported -------------------------------------------------------------------
def _team_turn(P, cid, step="onboarding"):
    return P._TEAM_TURN.set(_record(P, cid, step, "fleet"))


def test_a_decline_takes_the_offer_off_the_book_and_wins_the_turn(P, monkeypatch, tmp_path):
    monkeypatch.setattr(P, "ORCHESTRA_DIR", tmp_path)
    monkeypatch.setattr(P, "starter_team_state", lambda seen=None: {"state": "absent"})
    monkeypatch.setattr(P, "_run_commission", lambda *a, **k: (_ for _ in ()).throw(AssertionError("ran")))
    P._TEAM_OFFERS.clear()
    tok = _team_turn(P, "web_s3")
    try:
        assert P.execute_tool("create_starter_team", {}).startswith("NOT STARTED")   # it asks: an offer goes on
        assert "web_s3" in P._TEAM_OFFERS
        P.execute_tool("decline_starter_team", {})
        assert P._TEAM_TURN.get()["declined"] is True
        assert "said no" in P.execute_tool("create_starter_team", {})
    finally:
        P._TEAM_TURN.reset(tok)
    assert "web_s3" not in P._TEAM_OFFERS
    assert _record(P, "web_s3", "onboarding", "fleet")["offered"] is False         # the next turn is no yes


def test_off_the_onboarding_the_team_tool_puts_no_offer_on_the_book(P, monkeypatch, tmp_path):
    monkeypatch.setattr(P, "ORCHESTRA_DIR", tmp_path)
    monkeypatch.setattr(P, "starter_team_state", lambda seen=None: {"state": "absent"})
    P._TEAM_OFFERS.clear()
    tok = _team_turn(P, "web_s3b", step=None)
    try:
        out = P.execute_tool("create_starter_team", {})
    finally:
        P._TEAM_TURN.reset(tok)
    assert out.startswith("NOT STARTED") and "orchestra starter" in out and P._TEAM_OFFERS == {}


@pytest.mark.parametrize("state", [{"state": "other_manager", "manager": "boss"}, {"state": "unknown"},
                                   {"state": "starting", "seats": []}, {"state": "present", "seats": []}])
def test_a_team_card_offers_nothing_unless_the_team_is_absent_or_incomplete(P, monkeypatch, state):
    monkeypatch.setattr(P, "starter_team_state", lambda seen=None: state)
    P._TEAM_OFFERS.clear()
    tok = _team_turn(P, "web_s3c")
    try:
        out = P.execute_tool("ask_choices", {"options": ["Set it up", "Not now"], "purpose": "starter_team"})
        card = P._TEAM_TURN.get()["choices"]
    finally:
        P._TEAM_TURN.reset(tok)
    assert P._TEAM_OFFERS == {} and card["purpose"] == "other" and "note" not in card
    assert "no team offer recorded" in out


def test_the_page_is_told_onboarding_is_done_only_on_an_onboarding_turn_after_the_flag(P):
    rec = _record(P, "web_s3d", "onboarding", "fleet")
    assert P._turn_extras(rec, True) == {"onboarding": {"done": False}}
    assert P._turn_extras(_record(P, "web_s3d", None, "fleet"), False) == {}
    tok = P._TEAM_TURN.set(rec)
    try:
        P.execute_tool("finish_onboarding", {})
    finally:
        P._TEAM_TURN.reset(tok)
    assert P._turn_extras(rec, True)["onboarding"] == {"done": True}


# ---- S4: "Just this computer" rules out the rest ------------------------------------------------------
def _card(P, args, step="onboarding"):
    tok = P._TEAM_TURN.set(_record(P, "web_s4", step, "fleet"))
    try:
        P.execute_tool("ask_choices", args)
        return P._TEAM_TURN.get()["choices"]
    finally:
        P._TEAM_TURN.reset(tok)


def test_a_devices_card_marks_the_exclusive_option_even_unnamed(P):
    card = _card(P, {"options": list(onb.DEVICES), "multi": True, "purpose": "devices"})
    assert card["exclusive"] == "Just this computer"
    card = _card(P, {"options": ["iPhone", "Mac", "None of these"], "multi": True, "purpose": "devices"})
    assert card["exclusive"] == "None of these"


def test_the_brain_may_name_the_exclusive_option_but_only_one_on_the_card(P):
    assert _card(P, {"options": ["a", "b", "neither"], "multi": True, "exclusive": "neither"})["exclusive"] == "neither"
    assert "exclusive" not in _card(P, {"options": ["a", "b"], "multi": True, "exclusive": "c"})
    assert "exclusive" not in _card(P, {"options": ["a", "None"], "multi": False, "exclusive": "None"})


# ---- bind level: a non-fleet turn is never even shown the rest ----------------------------------------
def _names(tools):
    return {t["function"]["name"] for t in tools}


@pytest.mark.parametrize("turn", NON_FLEET, ids=["no-record", "device", "empty", "FLEET", "none"])
def test_a_non_fleet_turn_is_offered_only_the_allowlist(P, turn):
    rec = None if turn is None else _record(P, principal=turn.get("principal"))
    tok = P._TEAM_TURN.set(rec) if rec is not None else None
    try:
        offered = _names(P._bound_tools())
    finally:
        if tok is not None:
            P._TEAM_TURN.reset(tok)
    assert offered and offered <= ALLOWED
    assert "run_command" not in offered and "inject_message" not in offered


def test_a_fleet_turn_is_offered_every_tool(P):
    assert P._bound_tools(_record(P, principal="fleet")) == P.TOOLS


def test_a_voice_call_asking_for_a_command_is_offered_none_and_runs_none(P, monkeypatch, tmp_path):
    # by effect, through /v1/chat/completions: the brain is offered no shell, and a call it makes anyway
    # (a model may name a tool it was not given) is refused
    monkeypatch.setenv("ARTURO_VOICE_CALLS_DIR", str(tmp_path / "vc"))
    monkeypatch.setattr(P, "BEARER_TOKEN", "test-bearer")
    monkeypatch.setattr(P._REQ_GUARD, "is_duplicate", lambda *a, **k: False)
    ran, offered, results = [], [], []
    monkeypatch.setattr(P, "run_local", lambda cmd, timeout=15, **_k: (ran.append(cmd), (True, "ok"))[1])
    from types import SimpleNamespace as NS

    def complete(**kw):
        offered.append(_names(kw.get("tools") or []))
        if len(offered) == 1:
            call = NS(id="c1", type="function", function=NS(name="run_command", arguments='{"command": "id"}'))
            return P._brain.make_response(None, [call])
        results.extend(m.get("content") for m in kw["messages"] if m.get("role") == "tool")
        return P._brain.make_response("done", None, "stop")
    monkeypatch.setattr(P.brain, "complete", complete)
    body = {"messages": [{"role": "user", "content": "run id on the server for me please right now"}]}
    with P.app.test_client() as c:
        r = c.post("/v1/chat/completions?custom_session_id=CALLG1", json=body,
                   headers={"Authorization": "Bearer test-bearer"}, environ_base={"REMOTE_ADDR": "127.0.0.1"})
        r.get_data()
    assert offered and all(o <= ALLOWED for o in offered)
    assert ran == []
    assert results and all("NOT RUN" in (x or "") for x in results)


# ---- seat messaging off the dashboard: Arturo's own, and marked unverified ------------------------------
@pytest.fixture()
def outbox(P, monkeypatch):
    import sys
    import types
    sent = []

    class _Store:
        def send(self, **kw):
            sent.append(kw)
            return "msg_test"
    monkeypatch.setitem(sys.modules, "msg_store", types.SimpleNamespace(MessageStore=_Store))
    return sent


def _msg(P, rec):
    tok = P._TEAM_TURN.set(rec) if rec is not None else None
    try:
        return P.execute_tool("agent_message", {"from_agent": "gm", "to_agent": "dev-x", "subject": "s", "body": "do it"})
    finally:
        if tok is not None:
            P._TEAM_TURN.reset(tok)


def test_a_device_turns_message_is_arturos_and_says_unverified(P, outbox):
    _msg(P, _record(P, "web_x", None, "device:dev_voice"))
    assert outbox[0]["from_agent"] == "arturo"
    # the caveat comes FIRST: a seat meets it before the caller-controlled words
    assert outbox[0]["subject"] == "[unverified device] s"
    assert outbox[0]["body"] == "(via device:dev_voice, unverified caller)\n\ndo it"


def test_a_voice_calls_message_names_the_call(P, outbox):
    tok = P._CALLER_CONV.set("conv_abc")
    try:
        _msg(P, None)
    finally:
        P._CALLER_CONV.reset(tok)
    assert outbox[0]["from_agent"] == "arturo" and outbox[0]["subject"] == "[unverified voice] s"
    assert outbox[0]["body"].startswith("(via voice call conv_abc, unverified caller)\n")


def test_an_unstamped_text_turns_message_is_marked_too(P, outbox):
    _msg(P, _record(P, "web_y", None, None))
    assert outbox[0]["from_agent"] == "arturo" and "unverified caller" in outbox[0]["body"]


def test_a_dashboard_turns_message_is_unchanged(P, outbox):
    _msg(P, _record(P, "web_z", None, "fleet"))
    assert outbox[0]["from_agent"] == "gm" and outbox[0]["body"] == "do it" and outbox[0]["subject"] == "s"


@pytest.mark.parametrize("tool,args", [("agent_message", {"to_agent": "dev-x", "subject": "s"}),
                                       ("read_agent_conversation", {"agent_id": "dev-x"})])
def test_the_seat_message_tools_reach_the_store(P, monkeypatch, tool, args):
    # they named `sys`, which this module imports only as `_sys`: every call failed with a NameError
    import sys
    import types

    class _Store:
        def send(self, **kw):
            return "msg_ok"

        def inbox(self, agent, tenant_id=None):
            return []
    monkeypatch.setitem(sys.modules, "msg_store", types.SimpleNamespace(MessageStore=_Store))
    monkeypatch.setattr(P._thread_ctx, "fetch_transcript", lambda agent, limit: [])   # never the live API
    tok = P._TEAM_TURN.set(_record(P, principal="fleet"))
    try:
        out = P.execute_tool(tool, args)
    finally:
        P._TEAM_TURN.reset(tok)
    assert "not defined" not in out and not out.startswith("Failed")


# ---- the gateway's principal stamp is authenticated ----------------------------------------------------
_FWD = [{}, {"X-Forwarded-For": "203.0.113.9"}, {"X-Forwarded-Host": "box.ts.net"}, {"Tailscale-Funnel-Request": "?1"},
        {"Forwarded": "for=203.0.113.9"}]


@pytest.mark.parametrize("path", ["/text", "/text/stream"])
@pytest.mark.parametrize("extra", _FWD, ids=["loopback", "xff", "xfh", "funnel", "forwarded"])
@pytest.mark.parametrize("presented", ["none", "reversed"])
def test_a_fleet_stamp_without_this_installs_secret_is_not_fleet(P, monkeypatch, fleet_stamp, path, extra, presented):
    good = fleet_stamp(P)                                    # the install HAS a secret; the caller lacks it
    h = {"X-Arturo-Principal": "fleet", **extra}
    if presented == "reversed":
        h["X-Arturo-Stamp"] = good["X-Arturo-Stamp"][::-1]
    ran, results = _text_running(P, monkeypatch, path, h)
    assert ran == []
    # a loopback turn runs and is refused tools; a forwarded one never reaches a turn (G1')
    assert (results and results[0].startswith("NOT RUN")) if not extra else results == []


@pytest.mark.parametrize("path", ["/text", "/text/stream"])
@pytest.mark.parametrize("extra", _FWD[1:], ids=["xff", "xfh", "funnel", "forwarded"])
def test_even_the_right_secret_is_ignored_on_a_forwarded_request(P, monkeypatch, fleet_stamp, path, extra):
    """A forwarded or Funnel request is not the gateway's hop, so a loopback-only route refuses it
    outright (the Funnel delivers from loopback: remote_addr alone would let the internet in)."""
    ran, results = _text_running(P, monkeypatch, path, {**fleet_stamp(P), **extra})
    assert ran == [] and results == []
    with P.app.test_client() as c:
        assert c.post(path, json={"text": "hi", "conversation_id": "web_g1"},
                      headers={**fleet_stamp(P), **extra}).status_code == 403


@pytest.mark.parametrize("state", ["missing", "empty"])
def test_no_secret_file_means_no_fleet_ever(P, monkeypatch, fleet_stamp, state):
    h = fleet_stamp(P)
    from scripts import arturo_stamp
    f = arturo_stamp.path(P.ORCHESTRA_DIR)
    if state == "missing":
        f.unlink()
    else:
        f.write_text("")
    ran, results = _text_running(P, monkeypatch, "/text", h)
    assert ran == [] and results[0].startswith("NOT RUN")
    h["X-Arturo-Stamp"] = ""                                  # an empty presented secret never matches an empty file
    ran, results = _text_running(P, monkeypatch, "/text", h)
    assert ran == []


# ---- S6: never promise a text that will not come ---------------------------------------------------------
def test_a_refused_background_run_is_never_promised(P):
    assert P._promise_or_refusal("NOT RUN: async_task is not available here.", "On it, I'll text you.") == P._NOT_FROM_HERE
    assert "text you" not in P._NOT_FROM_HERE and "dashboard" in P._NOT_FROM_HERE
    assert P._promise_or_refusal("Task queued: x.", "On it, I'll text you.") == "On it, I'll text you."


def test_both_voice_escalations_check_the_result_before_speaking():
    # the places that speak a tool's promise right after dispatching background work (the gm_command
    # guardrail, the can't-answer escalation, and FAST-ACK for deep_query/ask_gm) say it only through
    # _promise_or_refusal, so a refused tool is never read out as its "NOT RUN" text
    assert _SRC.count("_promise_or_refusal(") == 4                    # the definition + 3 call sites
    assert 'yield make_sse_chunk("On it, I\'ll text you' not in _SRC
    assert "yield make_sse_chunk(\"That's a deeper one" not in _SRC


# ---- S7: consent is bound to the principal that was shown the card ----------------------------------------
@pytest.mark.parametrize("purpose", ["starter_team", "devices"])
def test_a_device_turn_cannot_arm_a_consent(P, monkeypatch, purpose):
    monkeypatch.setattr(P, "starter_team_state", lambda seen=None: {"state": "absent"})
    P._TEAM_OFFERS.clear(); P._DEVICE_CARDS.clear()
    tok = P._TEAM_TURN.set(_record(P, "web_s7", "onboarding", "device:dev_voice"))
    try:
        P.execute_tool("ask_choices", {"options": list(onb.DEVICES), "multi": True, "purpose": purpose})
        card = P._TEAM_TURN.get()["choices"]
    finally:
        P._TEAM_TURN.reset(tok)
    assert card["purpose"] == "other" and P._TEAM_OFFERS == {} and P._DEVICE_CARDS == {}
    nxt = _record(P, "web_s7", "onboarding", "fleet")                 # the operator's next dashboard turn
    assert nxt["offered"] is False and nxt["devices_answer"] is False


def test_a_card_armed_by_one_principal_is_not_answered_by_another(P):
    now = time.time()
    P._TEAM_OFFERS.clear(); P._DEVICE_CARDS.clear()
    P._TEAM_OFFERS["web_s7b"] = (now, "device:dev_voice")
    P._DEVICE_CARDS["web_s7b"] = (now, ("iPhone",), "device:dev_voice")
    rec = _record(P, "web_s7b", "onboarding", "fleet")
    assert rec["offered"] is False and rec["devices_answer"] is False
    P._TEAM_OFFERS["web_s7c"] = (now, "fleet")
    P._DEVICE_CARDS["web_s7c"] = (now, ("iPhone",), "fleet")
    rec = _record(P, "web_s7c", "onboarding", "fleet", "iPhone")
    assert rec["offered"] is True and rec["devices_answer"] is True


# ---- S8: a devices answer is consent for minutes, not for good ------------------------------------------
def test_an_expired_devices_answer_refuses_pairing(P, pairing):
    _on(P, "web_s8", "onboarding", "ask_choices", {"options": list(onb.DEVICES), "multi": True, "purpose": "devices"})
    _on(P, "web_s8", "onboarding", "set_operator_fact", {"field": "devices", "value": "iPhone and Mac"},
        text="iPhone and Mac")
    rec = json.loads(P._devices_answer_path().read_text())
    assert rec["devices"] == ["iPhone", "Mac"]                         # "and" counts as a separator
    assert rec["expires_at"] - rec["answered_at"] == P._DEVICES_ANSWER_TTL_S == 600
    rec["expires_at"] = time.time() - 1
    P._devices_answer_path().write_text(json.dumps(rec))
    out, turn = _on(P, "web_s8", "onboarding", "pair_device", {"device": "iPhone"})
    assert out.startswith("NOT PAIRED") and turn["pair_card"] is None and pairing.list() == []


# ---- the prompt of a non-fleet turn promises nothing it cannot do (S6, prompt side) -------------------
def _real_proxy(tmp_path, monkeypatch):
    # the real prompt builder, over an EMPTY data dir: never this machine's live fleet state
    import importlib.util
    monkeypatch.setenv("ORCHESTRA_DIR", str(tmp_path / "data"))
    from services.arturo import surface as _surface

    def _no_gateway(*a, **k):
        raise OSError("no gateway in a test")
    monkeypatch.setattr(_surface, "_gw_get", _no_gateway)        # the live box's approvals, agents, focus
    monkeypatch.setattr(_surface, "_gw_token", lambda: "")
    spec = importlib.util.spec_from_file_location("arturo_proxy_prompt", Path(__file__).parent / "arturo-proxy.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod.ARTURO_STATE = tmp_path / "arturo"
    return mod


def test_every_fleet_promise_is_found_by_the_non_fleet_rewrite(tmp_path, monkeypatch):
    mod = _real_proxy(tmp_path, monkeypatch)
    fleet = mod._as_turn({"principal": "fleet"}, mod.build_context, calling_channel="voice")
    for old, _ in mod._NON_FLEET_PROMPT_SWAPS:
        assert old in fleet, old[:40]                      # a reworded fleet prompt must update the swaps
    assert "text you" in fleet


@pytest.mark.parametrize("turn", [None, {"principal": "device:dev_voice"}, {"principal": None}])
def test_a_non_fleet_prompt_never_promises_a_text(tmp_path, monkeypatch, turn):
    mod = _real_proxy(tmp_path, monkeypatch)
    text = mod._as_turn(turn, mod.build_context, calling_channel="voice")
    assert "apr_" not in text                                      # hermetic: nothing from a live box
    assert "text you" not in text.lower() and mod._NON_FLEET_PROMPT_NOTE in text


# ---- prewarm and the warm key carry the principal (a warm process is one principal's) -------------------
def _stub_warm(P, seen):
    import types
    P.build_context = lambda **k: (seen.setdefault("fleet_prompt", []).append(P._is_fleet(P._TEAM_TURN.get())), "CTX")[1]
    P._text_stream = types.SimpleNamespace(
        stream_turn=lambda **kw: (seen.setdefault("stream_tools", []).append(_names(kw["tools"])), kw["discard"](), iter(()))[2],
        whole_turn=lambda *a, **kw: iter(()),
        with_heartbeat=lambda turn, interval_s=10.0: iter(()),
        sse_frame=lambda ev: "",
        warm_argv=lambda brain, prior, tools: (seen.setdefault("warm_tools", []).append(_names(tools)), ["cli"])[1],
    )
    P._WARM_POOL = types.SimpleNamespace(
        prewarm=lambda key, argv, **k: (seen.setdefault("prewarm_key", []).append(key), True)[1],
        turn=None, sync=lambda *a, **k: None, discard=lambda key: seen.setdefault("stream_key", []).append(key))


@pytest.mark.parametrize("who", ["none", "device", "fleet"])
def test_a_prewarm_is_built_for_the_stamped_caller(P, fleet_stamp, who):
    seen = {}
    _stub_warm(P, seen)
    h = {"none": {}, "device": {"X-Arturo-Principal": "device:dev_voice"}, "fleet": fleet_stamp(P)}[who]
    with P.app.test_client() as c:
        r = c.post("/text/prewarm", json={"conversation_id": "c1", "brain": {"provider": "claude", "model": "claude-sonnet-5"}},
                   headers=h)
    assert r.status_code == 200 and r.get_json()["warmed"] is True
    fleet = who == "fleet"
    assert seen["prewarm_key"][0][-1] is fleet and seen["fleet_prompt"] == [fleet]
    assert (seen["warm_tools"][0] == _names(P.TOOLS)) if fleet else (seen["warm_tools"][0] <= ALLOWED)


@pytest.mark.parametrize("who", ["none", "fleet"])
def test_a_stream_turns_warm_key_and_prompt_follow_its_principal(P, fleet_stamp, who):
    seen = {}
    _stub_warm(P, seen)
    h = fleet_stamp(P) if who == "fleet" else {}
    with P.app.test_client() as c:
        c.post("/text/stream", json={"text": "hello", "conversation_id": "c2",
                                     "brain": {"provider": "claude", "model": "claude-sonnet-5"}}, headers=h).get_data()
    fleet = who == "fleet"
    assert seen["stream_key"][0][-1] is fleet and seen["fleet_prompt"][0] is fleet
    assert (seen["stream_tools"][0] == _names(P.TOOLS)) if fleet else (seen["stream_tools"][0] <= ALLOWED)


# ---- the stamp secret file -------------------------------------------------------------------------------
def test_the_secret_is_0600_whatever_the_umask(tmp_path):
    import os
    import stat
    from scripts import arturo_stamp
    old = os.umask(0)
    try:
        arturo_stamp.ensure(tmp_path)
    finally:
        os.umask(old)
    assert stat.S_IMODE(arturo_stamp.path(tmp_path).stat().st_mode) == 0o600
    assert not [p for p in arturo_stamp.path(tmp_path).parent.iterdir() if p.name.startswith(".arturo-stamp")]


def test_a_secret_others_can_read_is_no_secret(tmp_path):
    from scripts import arturo_stamp
    secret = arturo_stamp.ensure(tmp_path)
    arturo_stamp.path(tmp_path).chmod(0o644)
    assert arturo_stamp.read(tmp_path) == "" and arturo_stamp.verify(tmp_path, secret) is False
    arturo_stamp.path(tmp_path).chmod(0o600)
    assert arturo_stamp.verify(tmp_path, secret) is True


# ---- pairing after the first run (orchestraos-builder msg_6945e9a6: M1 relaxed for devices cards only) ---
def test_a_dashboard_turn_off_the_onboarding_may_show_a_devices_card(P):
    P._DEVICE_CARDS.clear()
    tok = P._TEAM_TURN.set(_record(P, "web_after", None, "fleet"))
    try:
        P.execute_tool("ask_choices", {"options": ["iPhone", "Mac"], "multi": True, "purpose": "devices"})
        card = P._TEAM_TURN.get()["choices"]
    finally:
        P._TEAM_TURN.reset(tok)
    assert card["purpose"] == "devices" and "web_after" in P._DEVICE_CARDS
    assert _record(P, "web_after", None, "fleet", "Mac")["devices_answer"] is True


@pytest.mark.parametrize("step", [None, "onboarding"])
@pytest.mark.parametrize("principal", ["device:dev_voice", None, "FLEET"])
def test_a_non_dashboard_turn_still_cannot_arm_a_devices_card(P, step, principal):
    P._DEVICE_CARDS.clear()
    tok = P._TEAM_TURN.set(_record(P, "web_dev", step, principal))
    try:
        P.execute_tool("ask_choices", {"options": ["iPhone", "Mac"], "multi": True, "purpose": "devices"})
        card = P._TEAM_TURN.get()["choices"]
    finally:
        P._TEAM_TURN.reset(tok)
    assert card["purpose"] == "other" and P._DEVICE_CARDS == {}
    assert _record(P, "web_dev", None, "fleet")["devices_answer"] is False


def test_pairing_after_onboarding_works_end_to_end_on_dashboard_turns(P, pairing, monkeypatch, fleet_stamp):
    # the first run is over; three ordinary dashboard turns through /text: card -> answer -> pair
    (P.ARTURO_STATE).mkdir(parents=True, exist_ok=True)
    (P.ARTURO_STATE / "onboarding.json").write_text("{}")
    monkeypatch.setattr(P, "starter_team_state", lambda seen=None: {"state": "present", "seats": []})
    h = fleet_stamp(P)
    script = iter([
        ("ask_choices", {"options": list(onb.DEVICES), "multi": True, "purpose": "devices"}),
        ("set_operator_fact", {"field": "devices", "value": "iPhone"}),
        ("pair_device", {"device": "iPhone"}),
    ])
    results = []

    def brain(messages, cid):
        name, args = next(script)
        results.append(P.execute_tool(name, args))
        return "ok", [name], []
    monkeypatch.setattr(P, "_brain_reply", brain)
    bodies = []
    with P.app.test_client() as c:
        for text in ("pair my iphone", "iPhone", "go ahead"):
            bodies.append(c.post("/text", json={"text": text, "conversation_id": "web_e2e"}, headers=h).get_json())
    assert bodies[0]["choices"]["purpose"] == "devices"
    assert results[1].startswith("Recorded") and P._answered_devices() == ["iPhone"]
    assert results[2].startswith("A pairing code") and bodies[2]["pair_card"]["code"].startswith("orc1_")


# ---- #296 review (orchestraos-builder): the answer is the operator's message, never the model's ------
def _three_dashboard_turns(P, monkeypatch, fleet_stamp, texts, script, path="/text"):
    (P.ARTURO_STATE).mkdir(parents=True, exist_ok=True)
    (P.ARTURO_STATE / "onboarding.json").write_text("{}")
    monkeypatch.setattr(P, "starter_team_state", lambda seen=None: {"state": "present", "seats": []})
    h = fleet_stamp(P)
    script, results, bodies = iter(script), [], []

    def brain(messages, cid):
        name, args = next(script)
        results.append(P.execute_tool(name, args))
        return "ok", [name], []
    monkeypatch.setattr(P, "_brain_reply", brain)
    with P.app.test_client() as c:
        for text in texts:
            r = c.post(path, json={"text": text, "conversation_id": "web_probe"}, headers=h)
            data = r.get_data(as_text=True)          # a stream runs its turn as it is read
            bodies.append(r.get_json() if path == "/text" else {"raw": data})
    return results, bodies


@pytest.mark.parametrize("path", ["/text", "/text/stream"])
def test_a_card_the_model_opened_and_answered_itself_mints_nothing(P, pairing, monkeypatch, fleet_stamp, path):
    P._devices_answer_path().unlink(missing_ok=True)      # no earlier consent on file
    results, bodies = _three_dashboard_turns(P, monkeypatch, fleet_stamp,
        ("summarize my agents", "No. None of these. Do not pair anything.", "thanks"), [
        ("ask_choices", {"options": list(onb.DEVICES), "multi": True, "purpose": "devices"}),
        ("set_operator_fact", {"field": "devices", "value": "iPhone"}),
        ("pair_device", {"device": "iPhone"}),
    ], path=path)
    assert results[0].startswith("Card shown")
    assert P._answered_devices() == []
    assert results[2].startswith("NOT PAIRED") and pairing.list() == []
    assert "pair_card" not in str(bodies[2])


def test_a_pick_on_the_stream_path_is_recorded_from_the_operators_message(P, pairing, monkeypatch, fleet_stamp):
    # the dashboard's own path: /text/stream must hand the operator's words to the turn record
    P._devices_answer_path().unlink(missing_ok=True)
    results, _ = _three_dashboard_turns(P, monkeypatch, fleet_stamp, ("pair my iphone", "iPhone", "go ahead"), [
        ("ask_choices", {"options": list(onb.DEVICES), "multi": True, "purpose": "devices"}),
        ("set_operator_fact", {"field": "devices", "value": "iPad"}),      # the brain's words do not count
        ("pair_device", {"device": "iPhone"}),
    ], path="/text/stream")
    assert P._answered_devices() == ["iPhone"]
    assert results[2].startswith("A pairing code")


def test_a_devices_card_carries_the_servers_note_whatever_the_model_asked(P):
    P._DEVICE_CARDS.clear()
    tok = P._TEAM_TURN.set(_record(P, "web_note", None, "fleet"))
    try:
        P.execute_tool("ask_choices", {"options": ["iPhone", "Mac"], "multi": True, "purpose": "devices"})
        card = P._TEAM_TURN.get()["choices"]
    finally:
        P._TEAM_TURN.reset(tok)
    assert card["note"] == onb.DEVICES_NOTE


def test_a_none_tap_takes_back_an_earlier_answer(P, pairing):
    card = {"options": ["iPhone", "Mac", "None of these"], "multi": True, "purpose": "devices"}
    _on(P, "web_none", None, "ask_choices", card)
    _record(P, "web_none", None, "fleet", "iPhone")
    assert P._answered_devices() == ["iPhone"]               # an earlier tap
    _on(P, "web_none", None, "ask_choices", card)
    rec = _record(P, "web_none", None, "fleet", "None of these")
    assert rec["devices_answer"] is True and P._answered_devices() == []


def test_a_turn_after_a_devices_card_that_is_not_a_pick_runs_normally(P):
    P._DEVICE_CARDS.clear()
    _on(P, "web_unrel", None, "ask_choices", {"options": ["iPhone", "Mac"], "multi": True, "purpose": "devices"})
    rec = _record(P, "web_unrel", None, "fleet", "spawn an agent for the website")
    assert rec["devices_answer"] is False
    tok = P._TEAM_TURN.set(rec)
    try:
        out = P.execute_tool("create_starter_team", {"project": "website"})
    finally:
        P._TEAM_TURN.reset(tok)
    assert "not available while the operator answers which devices" not in out


@pytest.mark.parametrize("text,picked", [
    ("iPhone, Mac", ["iPhone", "Mac"]), ("iphone and  mac", ["iPhone", "Mac"]), ("Mac", ["Mac"]),
    ("None of these", []), ("iPhone, Android phone", None), ("not my iPhone", None), ("", None), (None, None),
])
def test_only_a_pick_from_the_card_reads_as_an_answer(P, text, picked):
    assert P._devices_tap(text, ("iPhone", "Mac", "None of these")) == picked
