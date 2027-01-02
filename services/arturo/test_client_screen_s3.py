"""ARTURO-V3 P1.1 slice S3 (playbook section E.3, ART-1 bullets 4-5), server core: a spoken reference reads the
observation acknowledged for THAT utterance; a fresh "what am I looking at" reads only the call's latest acknowledged
revision; when the target changed in between and timing matters the server says so (clarify) instead of guessing. The
screen and the discussion target are separate: navigation alone never changes the subject, only an explicit pin does,
and follow / pin / clear / disabled are the call's modes.

API under test (services/arturo/client_screen.py, extends S2's ScreenStore):
  bind_utterance(voice_session_id, principal, utterance_id) -> revision | refusal code (str)
  reference(voice_session_id, principal, utterance_id) -> (record, None) | (None, code); record["changed_since"] bool
  set_mode(voice_session_id, principal, "follow" | "disabled"); pin(voice_session_id, principal, entity); clear(...)
  focus(voice_session_id, principal) -> {"mode", "screen": {kind,id}|None, "discussion": {kind,id}|None}
"""
import pytest

from services.arturo import client_screen
from services.arturo.test_client_screen_s2 import T0, _obs, _store

GM = ("agent", "gm")
APR_A = ("approval", "apr_A")


def _call(page=None):
    s, clock = _store()
    sid = s.open_session("fleet", device="web")
    s.post(sid, "fleet", page or _obs(1, route="/agent/gm"))
    return s, clock, sid, s.open_voice("fleet", client_session_id=sid)


# ---- a reference binds the utterance's own observation --------------------------------------------------------------
def test_an_utterance_binds_the_revision_acknowledged_when_it_was_said():
    s, _, sid, call = _call()
    assert s.bind_utterance(call, "fleet", "u1") == 1
    s.post(sid, "fleet", _obs(2, route="/approvals/apr_A", entity=APR_A))
    rec, why = s.reference(call, "fleet", "u1")
    assert why is None and rec["revision"] == 1 and rec["route"] == "/agent/gm"


def test_a_reference_says_when_the_screen_changed_since_the_utterance():
    s, _, sid, call = _call()
    s.bind_utterance(call, "fleet", "u1")
    rec, _ = s.reference(call, "fleet", "u1")
    assert rec["changed_since"] is False
    s.post(sid, "fleet", _obs(2, route="/approvals/apr_A", entity=APR_A))
    rec, _ = s.reference(call, "fleet", "u1")
    assert rec["changed_since"] is True                    # the caller's "this" may mean either: clarify


def test_a_same_target_heartbeat_is_not_a_change():
    s, _, sid, call = _call()
    s.bind_utterance(call, "fleet", "u1")
    s.post(sid, "fleet", _obs(2, route="/agent/gm"))        # a heartbeat: new revision, same page
    rec, _ = s.reference(call, "fleet", "u1")
    assert rec["revision"] == 1 and rec["changed_since"] is False


def test_an_utterance_with_no_acknowledged_screen_binds_a_refusal_not_a_later_page():
    s, _ = _store()
    sid = s.open_session("fleet", device="web")
    call = s.open_voice("fleet", client_session_id=sid)
    assert s.bind_utterance(call, "fleet", "u1") == "missing"
    s.post(sid, "fleet", _obs(1))
    assert s.reference(call, "fleet", "u1") == (None, "missing")


def test_an_unknown_utterance_is_refused():
    s, _, _, call = _call()
    assert s.reference(call, "fleet", "never-bound") == (None, "unacknowledged")


def test_a_reference_is_read_only_by_the_calls_principal():
    s, _, _, call = _call()
    s.bind_utterance(call, "fleet", "u1")
    assert s.reference(call, "device:stranger", "u1") == (None, "unauthorized")
    assert s.bind_utterance(call, "device:stranger", "u2") == "unauthorized"


def test_a_bound_reference_still_expires_by_the_servers_receive_time():
    s, clock, _, call = _call()
    s.bind_utterance(call, "fleet", "u1")
    clock[0] = T0 + client_screen.RECORD_TTL_S + 1
    assert s.reference(call, "fleet", "u1") == (None, "expired")


# ---- the screen and the discussion target are separate ------------------------------------------------------------------
def test_navigation_alone_never_changes_the_discussion_target():
    s, _, sid, call = _call()
    f = s.focus(call, "fleet")
    assert f["mode"] == "follow" and f["screen"] == {"kind": "agent", "id": "gm"} and f["discussion"] is None
    s.post(sid, "fleet", _obs(2, route="/approvals/apr_A", entity=APR_A))
    f = s.focus(call, "fleet")
    assert f["screen"] == {"kind": "approval", "id": "apr_A"} and f["discussion"] is None


def test_an_explicit_pin_holds_the_subject_while_the_screen_moves_on():
    s, _, sid, call = _call()
    s.pin(call, "fleet", {"kind": "approval", "id": "apr_A"})
    s.post(sid, "fleet", _obs(2, route="/agent/gm"))
    f = s.focus(call, "fleet")
    assert f["mode"] == "pinned" and f["discussion"] == {"kind": "approval", "id": "apr_A"}
    assert f["screen"] == {"kind": "agent", "id": "gm"}


def test_clear_returns_to_follow_with_no_subject():
    s, _, _, call = _call()
    s.pin(call, "fleet", {"kind": "approval", "id": "apr_A"})
    s.clear(call, "fleet")
    f = s.focus(call, "fleet")
    assert f["mode"] == "follow" and f["discussion"] is None


def test_disabled_refuses_every_screen_read_until_follow():
    s, _, _, call = _call()
    s.bind_utterance(call, "fleet", "u1")
    s.set_mode(call, "fleet", "disabled")
    assert s.lookup_voice(call, "fleet") == (None, "disabled")
    assert s.reference(call, "fleet", "u1") == (None, "disabled")
    assert s.focus(call, "fleet")["screen"] is None
    s.set_mode(call, "fleet", "follow")
    assert s.lookup_voice(call, "fleet")[1] is None


@pytest.mark.parametrize("bad", [None, {"kind": "wallet", "id": "w1"}, {"kind": "agent", "id": "bad id"}, "apr_A"])
def test_a_pin_must_name_a_typed_entity(bad):
    s, _, _, call = _call()
    with pytest.raises(ValueError):
        s.pin(call, "fleet", bad)
    assert s.focus(call, "fleet")["mode"] == "follow"


def test_modes_and_pins_belong_to_the_calls_principal():
    s, _, _, call = _call()
    with pytest.raises(client_screen.Unauthorized):
        s.pin(call, "device:stranger", {"kind": "approval", "id": "apr_A"})
    with pytest.raises(client_screen.Unauthorized):
        s.set_mode(call, "device:stranger", "disabled")
    assert s.focus(call, "fleet")["mode"] == "follow"


def test_an_unknown_mode_is_refused():
    s, _, _, call = _call()
    with pytest.raises(ValueError):
        s.set_mode(call, "fleet", "pinned")                 # pinned is entered by pin(), never by name
    assert s.focus(call, "fleet")["mode"] == "follow"


def test_disabled_is_said_as_screen_unavailable():
    line = client_screen.refusal("disabled")
    assert "screen" in line.lower() and "unavailable" in line.lower()
    assert line != client_screen.refusal("no-such-code")       # its own reason, not the generic line


# ---- codex-arturo msg_37c2303b: a binding is immutable; evicted ids never rebind ------------------------------------------
def test_binding_the_same_utterance_again_keeps_the_first_revision():
    s, _, sid, call = _call()
    assert s.bind_utterance(call, "fleet", "u1") == 1
    s.post(sid, "fleet", _obs(2, route="/approvals/apr_A", entity=APR_A))
    assert s.bind_utterance(call, "fleet", "u1") == 1
    rec, _ = s.reference(call, "fleet", "u1")
    assert rec["revision"] == 1 and rec["changed_since"] is True


def test_a_refusal_bound_to_an_utterance_is_kept_too():
    s, _ = _store()
    sid = s.open_session("fleet", device="web")
    call = s.open_voice("fleet", client_session_id=sid)
    assert s.bind_utterance(call, "fleet", "u1") == "missing"
    s.post(sid, "fleet", _obs(1))
    assert s.bind_utterance(call, "fleet", "u1") == "missing"
    assert s.reference(call, "fleet", "u1") == (None, "missing")


def test_an_evicted_utterance_is_refused_and_never_rebound():
    s, _, _, call = _call()
    s.bind_utterance(call, "fleet", "u0")
    for i in range(1, client_screen.MAX_UTTERANCES + 1):
        s.bind_utterance(call, "fleet", f"u{i}")
    assert s.reference(call, "fleet", "u0") == (None, "evicted")
    assert s.bind_utterance(call, "fleet", "u0") == "evicted"
    assert s.reference(call, "fleet", "u0") == (None, "evicted")
    assert "unavailable" in client_screen.refusal("evicted").lower()


def test_a_strangers_bind_never_touches_the_calls_utterances():
    s, _, sid, call = _call()
    assert s.bind_utterance(call, "device:stranger", "u1") == "unauthorized"
    assert s.bind_utterance(call, "fleet", "u1") == 1


def test_an_old_retry_past_every_limit_is_refused_never_rebound():
    # codex-arturo msg_7ce66dbd: forgetting the eviction evidence let a retry of u0 bind a later page
    s, _, sid, call = _call()
    assert s.bind_utterance(call, "fleet", "u0") == 1
    s.post(sid, "fleet", _obs(2, route="/approvals/apr_A", entity=APR_A))
    cap = client_screen.MAX_UTTERANCES + client_screen.EVICTED_IDS
    results = [s.bind_utterance(call, "fleet", f"u{i}") for i in range(1, cap + 50)]
    assert results[-1] == "call_full" and "unavailable" in client_screen.refusal("call_full").lower()
    assert s.bind_utterance(call, "fleet", "u0") == "evicted"
    assert s.reference(call, "fleet", "u0") == (None, "evicted")
