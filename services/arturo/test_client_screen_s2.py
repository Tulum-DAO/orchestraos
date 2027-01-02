"""ARTURO-V3 P1.1 slice S2 (playbook section E.2), server core: a server-issued client_session_id per app instance or
browser tab, a voice_session_id bound to the client that opened the call, and one record per client session with a
monotonic revision, route, focused entity, overlay, selection, capture + receipt time, expiry, sharing and foreground.
The relay and native paths serialize the SAME fields. Unacknowledged, stale, reordered, backgrounded, unauthorized or
missing state is refused: the caller hears "screen unavailable", never another client's page.

Module under test: services/arturo/client_screen.py (new). The gateway /surface store and the clients are built on
this contract (the interface contract goes to gm with the S2 PR); these tests pin the server's rules only.
"""
import json

import pytest

from services.arturo import client_screen

T0 = 1_800_000_000.0
FIELDS = {"client_session_id", "principal", "device", "revision", "route", "entity", "overlay", "selection",
          "captured_at", "received_at", "expires_at", "sharing", "foreground"}


def _obs(rev, route="/agent/gm", entity=("agent", "gm"), **kw):
    o = {"revision": rev, "route": route, "entity": {"kind": entity[0], "id": entity[1]} if entity else None,
         "overlay": None, "selection": None, "captured_at": T0 + rev, "sharing": True, "foreground": True}
    o.update(kw)
    return o


def _store(now=T0):
    clock = [now]
    s = client_screen.ScreenStore(clock=lambda: clock[0])
    return s, clock


# ---- sessions are the server's --------------------------------------------------------------------------------------
def test_each_app_instance_or_tab_gets_its_own_server_issued_id():
    s, _ = _store()
    a = s.open_session("fleet", device="ios")
    b = s.open_session("fleet", device="web")
    c = s.open_session("fleet", device="web")                       # a second tab on the same account
    assert len({a, b, c}) == 3 and all(isinstance(x, str) and len(x) >= 16 for x in (a, b, c))


def test_a_client_cannot_post_to_a_session_it_was_not_issued_or_of_another_principal():
    s, _ = _store()
    sid = s.open_session("fleet", device="web")
    assert s.post("made-up-session-id", "fleet", _obs(1))["refused"] == "unknown_session"
    assert s.post(sid, "device:stranger", _obs(1))["refused"] == "unauthorized"


# ---- revisions ------------------------------------------------------------------------------------------------------
def test_a_post_is_acknowledged_with_its_revision_and_the_servers_receive_time():
    s, clock = _store()
    sid = s.open_session("fleet", device="web")
    clock[0] = T0 + 5
    ack = s.post(sid, "fleet", _obs(1))
    assert ack == {"client_session_id": sid, "revision": 1, "received_at": T0 + 5}


def test_a_reordered_or_repeated_revision_is_refused_and_never_replaces_the_newer_one():
    s, _ = _store()
    sid = s.open_session("fleet", device="web")
    s.post(sid, "fleet", _obs(2, route="/agent/gm"))
    assert s.post(sid, "fleet", _obs(1, route="/approvals/apr_old", entity=("approval", "apr_old")))["refused"] \
        == "reordered"
    assert s.post(sid, "fleet", _obs(2, route="/approvals/apr_x", entity=("approval", "apr_x")))["refused"] \
        == "reordered"
    rec, why = s.lookup(sid, "fleet")
    assert why is None and rec["revision"] == 2 and rec["route"] == "/agent/gm"


# ---- lookups refuse honestly ------------------------------------------------------------------------------------------
@pytest.mark.parametrize("obs,code", [
    (_obs(1, foreground=False), "backgrounded"),
    (_obs(1, sharing=False), "sharing_off"),
])
def test_a_backgrounded_or_not_sharing_client_is_unavailable(obs, code):
    s, _ = _store()
    sid = s.open_session("fleet", device="ios")
    s.post(sid, "fleet", obs)
    assert s.lookup(sid, "fleet") == (None, code)


def test_a_session_with_no_record_yet_is_missing():
    s, _ = _store()
    sid = s.open_session("fleet", device="web")
    assert s.lookup(sid, "fleet") == (None, "missing")


def test_an_old_record_expires_by_the_servers_receive_time_not_the_clients_clock():
    s, clock = _store()
    sid = s.open_session("fleet", device="web")
    s.post(sid, "fleet", _obs(1, captured_at=T0 + 10_000))           # a client clock far in the future buys nothing
    clock[0] = T0 + client_screen.RECORD_TTL_S + 1
    assert s.lookup(sid, "fleet") == (None, "expired")


def test_a_client_clock_in_the_past_neither_expires_a_fresh_record_nor_keeps_an_old_one():
    s, clock = _store()
    sid = s.open_session("fleet", device="web")
    s.post(sid, "fleet", _obs(1, captured_at=T0 - 10_000))
    clock[0] = T0 + client_screen.RECORD_TTL_S - 1
    rec, why = s.lookup(sid, "fleet")
    assert why is None and rec["revision"] == 1
    clock[0] = T0 + client_screen.RECORD_TTL_S + 1
    assert s.lookup(sid, "fleet") == (None, "expired")


def test_another_principal_can_never_read_a_session():
    s, _ = _store()
    sid = s.open_session("fleet", device="web")
    s.post(sid, "fleet", _obs(1))
    assert s.lookup(sid, "device:stranger") == (None, "unauthorized")


def test_a_lookup_pinned_to_a_revision_the_server_never_acknowledged_is_refused():
    s, _ = _store()
    sid = s.open_session("fleet", device="web")
    s.post(sid, "fleet", _obs(1))
    assert s.lookup(sid, "fleet", revision=3) == (None, "unacknowledged")
    rec, why = s.lookup(sid, "fleet", revision=1)
    assert why is None and rec["revision"] == 1


# ---- voice sessions are bound to the client that opened them ------------------------------------------------------------
def test_a_voice_session_reads_only_its_originating_client():
    s, _ = _store()
    web = s.open_session("fleet", device="web")
    ios = s.open_session("fleet", device="ios")
    s.post(web, "fleet", _obs(1, route="/agent/gm"))
    s.post(ios, "fleet", _obs(1, route="/approvals/apr_A", entity=("approval", "apr_A")))
    call = s.open_voice("fleet", client_session_id=web)
    rec, why = s.lookup_voice(call, "fleet")
    assert why is None and rec["route"] == "/agent/gm" and rec["client_session_id"] == web


def test_two_tabs_on_one_account_and_one_device_never_read_each_others_call():
    # the old install-wide per-device slot ("the latest web page") must fail this: same principal, same device
    s, _ = _store()
    tab_a, tab_b = s.open_session("fleet", device="web"), s.open_session("fleet", device="web")
    s.post(tab_a, "fleet", _obs(1, route="/agent/gm"))
    call = s.open_voice("fleet", client_session_id=tab_a)
    s.post(tab_b, "fleet", _obs(5, route="/approvals/apr_B", entity=("approval", "apr_B")))
    rec, why = s.lookup_voice(call, "fleet")
    assert why is None and rec["client_session_id"] == tab_a and rec["route"] == "/agent/gm"
    s.post(tab_a, "fleet", _obs(2, route="/projects/p1", entity=("project", "p1")))
    rec, _ = s.lookup_voice(call, "fleet")
    assert rec["route"] == "/projects/p1" and rec["revision"] == 2


def test_both_update_orders_give_each_call_its_own_client():
    # iOS on approval A + web on GM, updated in both orders (section E.4's first case, server half)
    for order in (("web", "ios"), ("ios", "web")):
        s, _ = _store()
        sids = {d: s.open_session("fleet", device=d) for d in ("web", "ios")}
        pages = {"web": _obs(1, route="/agent/gm"),
                 "ios": _obs(1, route="/approvals/apr_A", entity=("approval", "apr_A"))}
        for d in order:
            s.post(sids[d], "fleet", pages[d])
        for d in ("web", "ios"):
            rec, _ = s.lookup_voice(s.open_voice("fleet", client_session_id=sids[d]), "fleet")
            assert rec["route"] == pages[d]["route"], (order, d)


def test_a_closed_call_or_an_unknown_call_is_unavailable():
    s, _ = _store()
    web = s.open_session("fleet", device="web")
    s.post(web, "fleet", _obs(1))
    call = s.open_voice("fleet", client_session_id=web)
    s.close_voice(call)
    assert s.lookup_voice(call, "fleet") == (None, "closed")
    assert s.lookup_voice("no-such-call", "fleet") == (None, "unknown_session")


def test_a_voice_session_cannot_be_bound_to_another_principals_client():
    s, _ = _store()
    web = s.open_session("fleet", device="web")
    with pytest.raises(client_screen.Unauthorized):
        s.open_voice("device:stranger", client_session_id=web)


# ---- one wire shape for relay and native ----------------------------------------------------------------------------------
def test_relay_and_native_serialize_the_same_fields():
    s, _ = _store()
    sid = s.open_session("fleet", device="web")
    s.post(sid, "fleet", _obs(1, overlay={"kind": "agent", "id": "gm"}, selection={"kind": "card", "id": "c1"}))
    rec, _ = s.lookup(sid, "fleet")
    relay, native = client_screen.serialize(rec, path="relay"), client_screen.serialize(rec, path="native")
    assert json.dumps(relay) == json.dumps(native) and set(relay) == FIELDS     # byte for byte, key order included


def test_every_refusal_is_said_as_screen_unavailable():
    for code in ("missing", "expired", "backgrounded", "sharing_off", "unauthorized", "unacknowledged", "reordered",
                 "closed", "unknown_session"):
        line = client_screen.refusal(code)
        assert "screen" in line.lower() and "unavailable" in line.lower(), code


# ---- what a client sends is checked and never kept by reference ----------------------------------------------------------
@pytest.mark.parametrize("bad", [
    {"revision": 0}, {"revision": True}, {"revision": "2"}, {"route": "no-slash"}, {"route": None},
    {"entity": {"kind": "wallet", "id": "w1"}}, {"overlay": {"kind": "agent", "id": "bad id"}},
    {"sharing": "yes"}, {"foreground": 1}, {"captured_at": "now"},
])
def test_a_malformed_post_is_refused_and_changes_nothing(bad):
    s, _ = _store()
    sid = s.open_session("fleet", device="web")
    s.post(sid, "fleet", _obs(1))
    o = _obs(2)
    o.update(bad)
    assert s.post(sid, "fleet", o) == {"refused": "invalid"}
    rec, why = s.lookup(sid, "fleet")
    assert why is None and rec["revision"] == 1


def test_a_record_shares_nothing_with_the_post_or_the_reader():
    s, _ = _store()
    sid = s.open_session("fleet", device="web")
    o = _obs(1, selection={"kind": "card", "id": "c1"})
    s.post(sid, "fleet", o)
    o["selection"]["id"] = "injected"
    rec, _ = s.lookup(sid, "fleet")
    rec["entity"]["id"] = "other"
    again, _ = s.lookup(sid, "fleet")
    assert again["selection"] == {"kind": "card", "id": "c1"} and again["entity"] == {"kind": "agent", "id": "gm"}


def test_an_acknowledged_revision_past_the_history_reads_as_expired_not_unacknowledged():
    s, _ = _store()
    sid = s.open_session("fleet", device="web")
    for rev in range(1, client_screen.HISTORY + 2):
        s.post(sid, "fleet", _obs(rev))
    assert s.lookup(sid, "fleet", revision=1) == (None, "expired")
    assert s.lookup(sid, "fleet", revision=client_screen.HISTORY + 5) == (None, "unacknowledged")


def test_a_call_is_read_only_by_its_own_principal():
    s, _ = _store()
    web = s.open_session("fleet", device="web")
    s.post(web, "fleet", _obs(1))
    call = s.open_voice("fleet", client_session_id=web)
    assert s.lookup_voice(call, "device:stranger") == (None, "unauthorized")


def test_a_later_post_from_another_client_never_reaches_the_call():
    s, _ = _store()
    web = s.open_session("fleet", device="web")
    ios = s.open_session("fleet", device="ios")
    s.post(web, "fleet", _obs(1, route="/agent/gm"))
    call = s.open_voice("fleet", client_session_id=web)
    s.post(ios, "fleet", _obs(7, route="/approvals/apr_B", entity=("approval", "apr_B")))
    rec, why = s.lookup_voice(call, "fleet")
    assert why is None and rec["route"] == "/agent/gm"


def test_serialize_knows_only_the_two_paths():
    s, _ = _store()
    sid = s.open_session("fleet", device="web")
    s.post(sid, "fleet", _obs(1))
    rec, _ = s.lookup(sid, "fleet")
    with pytest.raises(ValueError):
        client_screen.serialize(rec, path="elsewhere")


# ---- codex-arturo msg_c9ce8e5e: pinned revision shapes, gaps, unrepresentable timestamps -----------------------------------
@pytest.mark.parametrize("bad", [True, 1.0, "1", 0, -1, None, [1]])
def test_a_pinned_revision_of_the_wrong_shape_is_refused_on_both_read_apis(bad):
    s, _ = _store()
    sid = s.open_session("fleet", device="web")
    s.post(sid, "fleet", _obs(1))
    call = s.open_voice("fleet", client_session_id=sid)
    if bad is None:                                              # None means "latest", the one allowed non-int
        assert s.lookup(sid, "fleet", revision=bad)[1] is None
        return
    assert s.lookup(sid, "fleet", revision=bad) == (None, "invalid")
    assert s.lookup_voice(call, "fleet", revision=bad) == (None, "invalid")


def test_a_skipped_revision_reads_as_never_acknowledged_even_after_eviction():
    s, _ = _store()
    sid = s.open_session("fleet", device="web")
    s.post(sid, "fleet", _obs(1))
    for rev in range(3, client_screen.HISTORY + 4):                 # revision 2 is never sent; 1 drops out of history
        s.post(sid, "fleet", _obs(rev))
    assert s.lookup(sid, "fleet", revision=2) == (None, "unacknowledged")
    assert s.lookup(sid, "fleet", revision=1) == (None, "expired")


@pytest.mark.parametrize("cap", [10 ** 400, float("inf"), float("-inf"), float("nan")])
def test_an_unrepresentable_capture_time_is_invalid_not_a_crash(cap):
    s, _ = _store()
    sid = s.open_session("fleet", device="web")
    assert s.post(sid, "fleet", _obs(1, captured_at=cap)) == {"refused": "invalid"}
    assert s.lookup(sid, "fleet") == (None, "missing")
