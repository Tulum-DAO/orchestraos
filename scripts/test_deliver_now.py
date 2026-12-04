"""Deliver now: the waiver (scripts/deliver_now.py) and the router's Claude mid-turn check."""
import importlib.util
import json
import os
import subprocess

import pytest

import scripts.deliver_now as D

_spec = importlib.util.spec_from_file_location(
    "message_router_dn", os.path.join(os.path.dirname(__file__), "message-router.py"))
mr = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(mr)

NOW = 1_800_000_000


def test_a_waiver_is_in_force_for_five_minutes_then_gone(tmp_path):
    rec = D.write_waiver(tmp_path, "gm", "shaw-iphone", now=NOW)
    assert rec == {"session": "gm", "by": "shaw-iphone", "at": NOW, "expires_at": NOW + D.WAIVER_S}
    assert D.active_waiver(tmp_path, "gm", now=NOW + D.WAIVER_S - 1)["by"] == "shaw-iphone"
    assert D.active_waiver(tmp_path, "gm", now=NOW + D.WAIVER_S) is None
    assert D.active_waiver(tmp_path, "other", now=NOW) is None          # one session only


@pytest.mark.parametrize("bad", ["../x", "a/b", "", "x" * 200, None])
def test_a_session_name_cannot_escape_the_waiver_folder(tmp_path, bad):
    with pytest.raises(ValueError):
        D.write_waiver(tmp_path, bad, "x", now=NOW)


def test_a_malformed_or_foreign_waiver_is_no_waiver(tmp_path):
    d = D.waiver_dir(tmp_path)
    d.mkdir(parents=True)
    (d / "gm.json").write_text("{not json")
    assert D.active_waiver(tmp_path, "gm", now=NOW) is None
    (d / "gm.json").write_text(json.dumps({"session": "ops", "expires_at": NOW + 99}))
    assert D.active_waiver(tmp_path, "gm", now=NOW) is None
    (d / "gm.json").write_text(json.dumps({"session": "gm", "expires_at": True}))
    assert D.active_waiver(tmp_path, "gm", now=NOW) is None


def test_waiting_summary_names_the_latest_hold_reason():
    holds = {
        "gm|breathe-window": {"logged_at": NOW - 300, "msgs": {"m1": {"seen_at": NOW - 200}}},
        "gm|not-idle": {"logged_at": NOW - 100, "msgs": {"m1": {"seen_at": NOW - 10}}},
        "ops|attached-active": {"msgs": {"m9": {"seen_at": NOW}}},
    }
    rows = [{"id": "m1", "from_agent": "pm", "subject": "s", "created_at": "2027-01-15T08:00:00+00:00"}]
    out = D.waiting_summary(rows, holds, "gm", now=NOW)
    assert out["count"] == 1 and out["messages"][0]["from"] == "pm"
    assert out["reason"] == D.REASONS["not-idle"]
    assert D.waiting_summary([], holds, "gm", now=NOW) == {"count": 0, "messages": [], "reason": None}
    assert "next delivery pass" in D.waiting_summary(rows, {}, "gm", now=NOW)["reason"]


class _R:
    def __init__(self, out, rc=0):
        self.stdout, self.returncode = out, rc


def _pane(monkeypatch, ansi, hook=None):
    monkeypatch.setattr(mr, "hook_state", lambda s: hook)
    monkeypatch.setattr(mr, "tmux", lambda *a, **k: _R(ansi))
    monkeypatch.setattr(mr, "pane_split", lambda s, r="claude": ([], ansi.split("\n")[-1], True))


def test_claude_mid_turn_takes_a_message_only_into_an_empty_composer(monkeypatch):
    _pane(monkeypatch, "✻ Thinking… (12s · esc to interrupt)\n❯ ")
    assert mr.claude_mid_turn_safe("gm") is True


def test_typed_text_in_the_box_is_never_waived(monkeypatch):
    _pane(monkeypatch, "✻ Thinking… (12s · esc to interrupt)\n❯ half a sentence the human is typing")
    assert mr.claude_mid_turn_safe("gm") is False


def test_a_permission_dialog_is_never_waived(monkeypatch):
    _pane(monkeypatch, "Do you want to proceed?\n 1. Yes\n 2. No")           # no composer on screen
    assert mr.claude_mid_turn_safe("gm") is False
    _pane(monkeypatch, "❯ ", hook=("waiting_permission", NOW))
    assert mr.claude_mid_turn_safe("gm") is False


def test_a_stranded_paste_chip_is_never_waived(monkeypatch):
    _pane(monkeypatch, "❯ [Pasted text #1 +12 lines]")
    assert mr.claude_mid_turn_safe("gm") is False


def test_the_router_reads_waivers_from_its_own_data_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(mr, "ORCHESTRA_DIR", tmp_path)
    assert mr.deliver_now_waiver("gm") is None
    D.write_waiver(tmp_path, "gm", "web")
    assert mr.deliver_now_waiver("gm")["by"] == "web"


# ---- gateway ---------------------------------------------------------------------------------
import scripts.watch_gateway as G
from scripts.test_gateway_scopes import _call, _run, _with_store


def test_held_is_read_and_deliver_now_is_message():
    assert G.ROUTE_SCOPES[("GET", "/held")] == "read"
    assert G.ROUTE_SCOPES[("POST", "/deliver-now")] == "message"


def test_a_read_only_device_cannot_deliver_now(monkeypatch, tmp_path):
    _, _, read_only = _with_store(monkeypatch, tmp_path, ["read"])
    resp, reached, _ = _call("POST", "/deliver-now", {"Authorization": f"Bearer {read_only}"})
    assert resp.status == 403 and not reached


class _Req(dict):
    def __init__(self, body=None, query=None, principal=None, actor=None):
        super().__init__()
        self._body, self.query, self.method = body, query or {}, "POST"
        self.headers = {"X-Actor": actor} if actor else {}
        if principal is not None:
            self["principal"] = principal

    async def json(self):
        return self._body


def _gw(monkeypatch, tmp_path, sessions=("gm",)):
    monkeypatch.setattr(G, "ORCH_DIR", tmp_path)
    monkeypatch.setattr(G, "_tmux_session_names", lambda: set(sessions))
    monkeypatch.setattr(G, "_protected_refusal", lambda req, s: None)
    kicks = []
    monkeypatch.setattr(G, "_kick_router", lambda: kicks.append(1) or True)
    monkeypatch.setattr(G, "_last_kick", {"at": -1e18})
    monkeypatch.setattr(G, "_waiting_for", lambda s: {"count": 1, "messages": [], "reason": "x"})
    return kicks


def test_deliver_now_writes_a_waiver_naming_who_pressed_it_and_kicks_the_router(monkeypatch, tmp_path):
    kicks = _gw(monkeypatch, tmp_path)
    resp = _run(G.handle_deliver_now(_Req({"session": "gm"}, principal={"id": "d1", "label": "Shaw iPhone", "scopes": ["message"]})))
    body = json.loads(resp.body)
    assert resp.status == 200 and body["waiver"]["by"] == "Shaw iPhone" and kicks == [1]
    assert D.active_waiver(tmp_path, "gm")["by"] == "Shaw iPhone"


def test_deliver_now_refuses_an_unknown_or_protected_session(monkeypatch, tmp_path):
    _gw(monkeypatch, tmp_path)
    resp = _run(G.handle_deliver_now(_Req({"session": "nope"}, principal={"id": "d", "scopes": ["message"]})))
    assert resp.status == 404 and D.active_waiver(tmp_path, "nope") is None
    monkeypatch.setattr(G, "_protected_refusal", lambda req, s: {"ok": False, "error": "protected"})
    resp = _run(G.handle_deliver_now(_Req({"session": "gm"}, principal={"id": "d", "scopes": ["message"]})))
    assert resp.status == 403 and D.active_waiver(tmp_path, "gm") is None


def test_held_reports_the_waiting_mail_and_any_waiver(monkeypatch, tmp_path):
    _gw(monkeypatch, tmp_path)
    req = _Req(query={"session": "gm"}, principal={"id": "d", "scopes": ["read"]})
    body = json.loads(_run(G.handle_held(req)).body)
    assert body["count"] == 1 and body["waiver"] is None


def test_only_a_person_presses_deliver_now(monkeypatch, tmp_path):
    # codex R1: the bare fleet token (what agents hold) with no actor, or an automation actor,
    # must not create a waiver; the dashboard (operator:web) and a paired device may.
    _gw(monkeypatch, tmp_path)
    legacy = {"id": "legacy", "label": "fleet", "scopes": ["*"]}
    assert _run(G.handle_deliver_now(_Req({"session": "gm"}, principal=legacy))).status == 403
    assert _run(G.handle_deliver_now(_Req({"session": "gm"}, principal=legacy, actor="automation:bot"))).status == 403
    assert D.active_waiver(tmp_path, "gm") is None
    resp = _run(G.handle_deliver_now(_Req({"session": "gm"}, principal=legacy, actor="operator:web:shaw")))
    assert resp.status == 200 and D.active_waiver(tmp_path, "gm")["by"] == "operator:web:shaw"


def test_presses_start_at_most_one_router_pass_per_30_s(monkeypatch, tmp_path):
    kicks = _gw(monkeypatch, tmp_path)
    for _ in range(5):
        _run(G.handle_deliver_now(_Req({"session": "gm"}, principal={"id": "d1", "label": "phone", "scopes": ["message"]})))
    assert kicks == [1]


# ---- gm msg_23eb0458 (12-04): a press on one chip delivers THAT message, never another held one ------------------

def test_a_waiver_for_one_message_waives_only_that_message(tmp_path, monkeypatch):
    rec = D.write_waiver(tmp_path, "gm", "web", now=NOW, message_id="msg_abc_1")
    assert rec["message_ids"] == ["msg_abc_1"]
    assert "message_ids" not in D.write_waiver(tmp_path, "ops", "web", now=NOW)   # a session press names none
    monkeypatch.setattr(mr, "ORCHESTRA_DIR", tmp_path)
    monkeypatch.setattr(D.time, "time", lambda: NOW + 1)
    assert mr.deliver_now_waiver_for("gm", "msg_abc_1")["by"] == "web"
    assert mr.deliver_now_waiver_for("gm", "msg_other_2") is None       # another held message is not waived
    assert mr.deliver_now_waiver_for("ops", "msg_any_3")["by"] == "web"  # a session-wide press waives every row


def test_the_router_asks_for_the_waiver_of_the_row_it_is_delivering():
    src = open(os.path.join(os.path.dirname(__file__), "message-router.py")).read()
    assert '_dn = deliver_now_waiver_for(session, msg["id"])' in src
    assert "_dn = deliver_now_waiver(session)\n" not in src


def test_deliver_now_with_a_message_id_waives_that_pending_row_only(monkeypatch, tmp_path):
    _gw(monkeypatch, tmp_path)
    pending = {("gm", "msg_held_1")}
    monkeypatch.setattr(G, "_pending_for_session", lambda s, mid: (s, mid) in pending)
    who = {"id": "d1", "label": "Shaw iPhone", "scopes": ["message"]}
    resp = _run(G.handle_deliver_now(_Req({"session": "gm", "message_id": "msg_held_1"}, principal=who)))
    body = json.loads(resp.body)
    assert resp.status == 200 and body["waiver"] is None and body["waiver_messages"] == ["msg_held_1"]
    assert D.active_waiver(tmp_path, "gm")["message_ids"] == ["msg_held_1"]


def test_deliver_now_refuses_a_message_that_is_not_pending_here(monkeypatch, tmp_path):
    _gw(monkeypatch, tmp_path)
    monkeypatch.setattr(G, "_pending_for_session", lambda s, mid: False)
    who = {"id": "d1", "label": "phone", "scopes": ["message"]}
    gone = _run(G.handle_deliver_now(_Req({"session": "gm", "message_id": "msg_done_1"}, principal=who)))
    assert gone.status == 404 and json.loads(gone.body)["error"] == "message not pending"
    for bad in ("../x", "stq_0123456789abcdef", 7, "msg_" + "x" * 90):
        r = _run(G.handle_deliver_now(_Req({"session": "gm", "message_id": bad}, principal=who)))
        assert r.status == 400, bad
    assert D.active_waiver(tmp_path, "gm") is None                       # nothing waived on a refusal


def test_pending_for_session_reads_the_store(monkeypatch, tmp_path):
    import sqlite3
    db = tmp_path / "tasks.db"
    c = sqlite3.connect(db)
    c.execute("create table messages (id text, to_agent text, status text)")
    c.executemany("insert into messages values (?,?,?)", [("msg_a_1", "gm", "pending"), ("msg_b_2", "gm", "delivered"),
                                                          ("msg_c_3", "ops", "pending"), ("msg_d_4", "gm-agent", "pending"),
                                                          ("msg_e_5", "gm-agent-g7", "pending")])
    c.commit(); c.close()

    class _S:
        def _conn(self):
            return sqlite3.connect(db)
    monkeypatch.setattr(G, "_held_store", lambda: _S())
    monkeypatch.setattr(G, "ORCH_DIR", tmp_path)
    monkeypatch.setattr(G, "_load_json", lambda p: {"agents": {"gm-agent": {"tmux_session": "gm"}}})
    assert G._pending_for_session("gm", "msg_a_1") is True
    assert G._pending_for_session("gm", "msg_d_4") is True              # addressed to the agent on that session
    assert G._pending_for_session("gm", "msg_b_2") is False             # delivered already
    assert G._pending_for_session("gm", "msg_c_3") is False             # another seat's mail
    assert G._pending_for_session("gm", "msg_e_5") is True              # parked under an earlier generation's name


# ---- Claude gate on 6c0eb2b7 ---------------------------------------------------------------------------------------

def test_presses_merge_a_chip_never_narrows_a_session_press_and_two_chips_both_hold(tmp_path):
    D.write_waiver(tmp_path, "gm", "web", now=NOW, message_id="msg_a_1")
    both = D.write_waiver(tmp_path, "gm", "web", now=NOW + 10, message_id="msg_b_2")
    assert both["message_ids"] == ["msg_a_1", "msg_b_2"]
    assert D.waives(D.active_waiver(tmp_path, "gm", now=NOW + 11), "msg_a_1")      # A keeps its waiver after B
    wide = D.write_waiver(tmp_path, "gm", "web", now=NOW + 20)
    assert D.session_wide(wide)
    still = D.write_waiver(tmp_path, "gm", "chip", now=NOW + 30, message_id="msg_c_3")
    assert D.session_wide(still) and D.waives(still, "msg_z_9")                    # a chip never narrows the banner
    assert still["by"] == "web" and still["expires_at"] == wide["expires_at"]       # ... nor renews it
    gone = D.write_waiver(tmp_path, "ops", "web", now=NOW, message_id="msg_a_1")
    assert D.write_waiver(tmp_path, "ops", "web", now=NOW + D.WAIVER_S + 1, message_id="msg_b_2")["message_ids"] == ["msg_b_2"]
    assert gone["message_ids"] == ["msg_a_1"]                                     # an expired waiver merges nothing


def test_a_chip_waiver_never_opens_the_stale_digest():
    src = open(os.path.join(os.path.dirname(__file__), "message-router.py")).read()
    i = src.index("and is_digest_session(session):")
    assert "and not (_dn_waived and not deliver_now_session_wide(_dn))" in src[i - 400:i]
    assert mr.deliver_now_session_wide({"session": "gm"}) is True
    assert mr.deliver_now_session_wide({"session": "gm", "message_ids": ["msg_a_1"]}) is False
    assert mr.deliver_now_session_wide(None) is False


def test_held_lists_chip_presses_apart_from_the_session_press(monkeypatch, tmp_path):
    _gw(monkeypatch, tmp_path)
    req = _Req(query={"session": "gm"}, principal={"id": "d", "scopes": ["read"]})
    D.write_waiver(tmp_path, "gm", "web", message_id="msg_a_1")
    body = json.loads(_run(G.handle_held(req)).body)
    assert body["waiver"] is None and body["waiver_messages"] == ["msg_a_1"]     # the banner keeps its button
    D.write_waiver(tmp_path, "gm", "web")
    body = json.loads(_run(G.handle_held(req)).body)
    assert body["waiver"]["by"] == "web" and "waiver_messages" not in body
