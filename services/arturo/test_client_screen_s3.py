"""ARTURO-V3 P1.1 slice S3 (playbook section E.3, ART-1 bullets 4-5), server core: a spoken reference reads the
observation acknowledged for THAT utterance; a fresh "what am I looking at" reads only the call's latest acknowledged
revision; when the target changed in between and timing matters the server says so (clarify) instead of guessing. The
screen and the discussion target are separate: navigation alone never changes the subject, only an explicit pin does,
and follow / pin / clear / disabled are the call's modes.

Utterance ids are SERVER-ISSUED per call as a monotonic sequence (gm ruling msg_1e5e0a26): open_utterance mints the
next id and binds it; bind_utterance is the echo/retry path and never binds anew. The call keeps a rejection floor (the
highest id issued), so an old retry past any eviction refuses ("replayed") instead of reading a later page.

API under test (services/arturo/client_screen.py, extends S2's ScreenStore):
  open_utterance(voice_session_id, principal) -> (utterance_id, revision | refusal code)
  bind_utterance(voice_session_id, principal, utterance_id) -> the stored binding | refusal code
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
    u1, bound = s.open_utterance(call, "fleet")
    assert bound == 1
    s.post(sid, "fleet", _obs(2, route="/approvals/apr_A", entity=APR_A))
    rec, why = s.reference(call, "fleet", u1)
    assert why is None and rec["revision"] == 1 and rec["route"] == "/agent/gm"


def test_utterance_ids_are_issued_by_the_server_in_order():
    s, _, _, call = _call()
    ids = [s.open_utterance(call, "fleet")[0] for _ in range(client_screen.MAX_UTTERANCES + 10)]
    assert ids == sorted(ids) and len(set(ids)) == len(ids) and all(isinstance(i, int) for i in ids)


def test_a_reference_says_when_the_screen_changed_since_the_utterance():
    s, _, sid, call = _call()
    u1, _ = s.open_utterance(call, "fleet")
    rec, _ = s.reference(call, "fleet", u1)
    assert rec["changed_since"] is False
    s.post(sid, "fleet", _obs(2, route="/approvals/apr_A", entity=APR_A))
    rec, _ = s.reference(call, "fleet", u1)
    assert rec["changed_since"] is True                    # the caller's "this" may mean either: clarify


def test_a_same_target_heartbeat_is_not_a_change():
    s, _, sid, call = _call()
    u1, _ = s.open_utterance(call, "fleet")
    s.post(sid, "fleet", _obs(2, route="/agent/gm"))        # a heartbeat: new revision, same page
    rec, _ = s.reference(call, "fleet", u1)
    assert rec["revision"] == 1 and rec["changed_since"] is False


def test_an_utterance_with_no_acknowledged_screen_binds_a_refusal_not_a_later_page():
    s, _ = _store()
    sid = s.open_session("fleet", device="web")
    call = s.open_voice("fleet", client_session_id=sid)
    u1, bound = s.open_utterance(call, "fleet")
    assert bound == "missing"
    s.post(sid, "fleet", _obs(1))
    assert s.reference(call, "fleet", u1) == (None, "missing")
    assert s.bind_utterance(call, "fleet", u1) == "missing"


def test_an_id_the_server_never_issued_is_refused():
    s, _, _, call = _call()
    u1, _ = s.open_utterance(call, "fleet")
    assert s.reference(call, "fleet", u1 + 1) == (None, "unacknowledged")
    assert s.bind_utterance(call, "fleet", u1 + 1) == "unacknowledged"
    for bad in ("u1", True, 1.0, None):
        assert s.reference(call, "fleet", bad) == (None, "invalid")
        assert s.bind_utterance(call, "fleet", bad) == "invalid"


def test_a_reference_is_read_only_by_the_calls_principal():
    s, _, _, call = _call()
    u1, _ = s.open_utterance(call, "fleet")
    assert s.reference(call, "device:stranger", u1) == (None, "unauthorized")
    assert s.open_utterance(call, "device:stranger") == (None, "unauthorized")
    assert s.bind_utterance(call, "device:stranger", u1) == "unauthorized"


def test_a_bound_reference_still_expires_by_the_servers_receive_time():
    s, clock, _, call = _call()
    u1, _ = s.open_utterance(call, "fleet")
    clock[0] = T0 + client_screen.RECORD_TTL_S + 1
    assert s.reference(call, "fleet", u1) == (None, "expired")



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
    u1, _ = s.open_utterance(call, "fleet")
    s.set_mode(call, "fleet", "disabled")
    assert s.lookup_voice(call, "fleet") == (None, "disabled")
    assert s.reference(call, "fleet", u1) == (None, "disabled")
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


# ---- codex-arturo msg_37c2303b / msg_a885ce58: bindings immutable, replays refused past any eviction ------------------------
def test_echoing_an_utterance_id_returns_its_first_binding():
    s, _, sid, call = _call()
    u1, _ = s.open_utterance(call, "fleet")
    s.post(sid, "fleet", _obs(2, route="/approvals/apr_A", entity=APR_A))
    assert s.bind_utterance(call, "fleet", u1) == 1
    rec, _ = s.reference(call, "fleet", u1)
    assert rec["revision"] == 1 and rec["changed_since"] is True


def test_an_evicted_utterance_is_refused_and_never_rebound():
    s, _, sid, call = _call()
    u0, _ = s.open_utterance(call, "fleet")
    for _ in range(client_screen.MAX_UTTERANCES):
        s.open_utterance(call, "fleet")
    s.post(sid, "fleet", _obs(2, route="/approvals/apr_A", entity=APR_A))
    assert s.reference(call, "fleet", u0) == (None, "evicted")
    assert s.bind_utterance(call, "fleet", u0) == "replayed"
    assert s.reference(call, "fleet", u0) == (None, "evicted")
    for code in ("evicted", "replayed"):
        assert "unavailable" in client_screen.refusal(code).lower()


def test_an_old_retry_past_far_more_than_every_limit_is_refused_never_rebound():
    # codex's repro: bind u0, thousands of later utterances, retry u0 -> must never read the later page
    s, _, sid, call = _call()
    u0, _ = s.open_utterance(call, "fleet")
    s.post(sid, "fleet", _obs(2, route="/approvals/apr_A", entity=APR_A))
    for _ in range(client_screen.MAX_UTTERANCES * 20):
        s.open_utterance(call, "fleet")
    assert s.bind_utterance(call, "fleet", u0) == "replayed"
    assert s.reference(call, "fleet", u0) == (None, "evicted")
    u_new, bound = s.open_utterance(call, "fleet")        # a new utterance above the floor still binds
    assert u_new > u0 and bound == 2
    assert len(s._calls[call]["utterances"]) <= client_screen.MAX_UTTERANCES


def test_a_strangers_calls_never_touch_the_calls_utterances():
    s, _, _, call = _call()
    assert s.open_utterance(call, "device:stranger") == (None, "unauthorized")
    u1, bound = s.open_utterance(call, "fleet")
    assert bound == 1 and s.bind_utterance(call, "fleet", u1) == 1
