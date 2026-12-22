"""Sign in to Claude from the phone: who may run it (gateway /auth/*), how the sign-in card is served and closed, and
the watcher's quiet warnings (auth_watch). The sign-in itself is stubbed here; test_claude_auth.py drives it with a fake
CLI."""
import json
import sys
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import auth_watch as AW  # noqa: E402
from approval_schema import ApprovalStore  # noqa: E402

NOW = 1_800_000_000.0


@pytest.fixture
def data(tmp_path, monkeypatch):
    (tmp_path / "state").mkdir()
    cfg = tmp_path / "cfg"; cfg.mkdir()
    monkeypatch.setenv("APPROVAL_DDL_ARMED", "all")
    monkeypatch.setenv("ORCHESTRA_DIR", str(tmp_path))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(cfg))
    monkeypatch.setenv("AUTH_WATCH_LOGS", "")
    monkeypatch.delenv("ORCHESTRA_DASHBOARD_URL", raising=False)
    return tmp_path


@pytest.fixture
def store(data):
    s = ApprovalStore(db_path=str(data / "state" / "tasks.db"))
    s.migrate()
    return s


def login(data, hours_left):
    (data / "cfg" / ".credentials.json").write_text(json.dumps(
        {"claudeAiOauth": {"refreshTokenExpiresAt": int((NOW + hours_left * 3600) * 1000)}}))


# --------------------------------------------------------------------------- who may sign in

class _Req:
    def __init__(self, principal, body=None, caps=""):
        self._principal, self._body = principal, body
        self.headers = {"X-Client-Capabilities": caps} if caps else {}
        self.transport = None
        self.can_read_body = body is not None

    def __contains__(self, k):
        return k == "principal"

    def __getitem__(self, k):
        return self._principal

    async def json(self):
        return self._body


@pytest.fixture
def gw(monkeypatch, store):
    import watch_gateway as WG
    calls = []

    class Fake:
        def status(self):
            calls.append("status"); return {"state": "ok"}

        def start(self):
            calls.append("start"); return 200, {"episode": "ep_1", "url": "https://claude.com/x", "expires_at": "z"}

        def code(self, episode, code):
            calls.append(("code", episode)); return 200, {"result": "signed_in"}

    monkeypatch.setattr(WG, "_SIGNIN", Fake())
    monkeypatch.setattr(WG, "_authorized", lambda r: True)
    monkeypatch.setattr(WG, "_peer_is_api", lambda r: False)
    monkeypatch.setattr(WG, "_migrated_store", lambda: store)
    return WG, calls


LEGACY = {"id": "legacy", "label": "fleet", "scopes": ["*"]}
ADMIN_DEV = {"id": "d1", "label": "shaw-phone", "scopes": ["read", "approve", "admin"]}
READ_DEV = {"id": "d2", "label": "quest", "scopes": ["read", "approve"]}
FRIDAY = {"id": "d3", "label": "friday", "scopes": ["register", "admin"]}


async def test_only_an_admin_device_or_the_api_may_start_a_sign_in(gw, monkeypatch):
    WG, calls = gw
    for who in (LEGACY, READ_DEV, FRIDAY, None):
        r = await WG.handle_auth_start(_Req(who))
        assert r.status == 403 and json.loads(r.body)["error"].startswith("This device can't do this"), who
        r = await WG.handle_auth_code(_Req(who, {"episode": "ep_1", "code": "x"}))
        assert r.status == 403, who
        r = await WG.handle_auth_status(_Req(who))
        assert r.status == 403, who
    assert calls == [], "a refused caller never starts a process or reaches the sign-in"
    r = await WG.handle_auth_start(_Req(ADMIN_DEV))
    assert r.status == 200 and json.loads(r.body)["episode"] == "ep_1"
    monkeypatch.setattr(WG, "_peer_is_api", lambda r: True)
    r = await WG.handle_auth_start(_Req(LEGACY))
    assert r.status == 200, "the fleet bearer from the API service (it checked install admin for the web)"
    r = await WG.handle_auth_start(_Req(READ_DEV))
    assert r.status == 403, "the API peer vouches only for the fleet bearer it uses, not for a device token"
    monkeypatch.setattr(WG, "_authorized", lambda r: False)
    assert (await WG.handle_auth_status(_Req(ADMIN_DEV))).status == 401


def test_the_routes_need_admin_and_are_advertised():
    import watch_gateway as WG
    for k in (("GET", "/auth/status"), ("POST", "/auth/start"), ("POST", "/auth/code")):
        assert WG.ROUTE_SCOPES[k] == "admin", k
    src = Path(WG.__file__).read_text()
    assert '"voice_reopen", "claude_auth"]' in src


def test_the_peer_check_reads_the_process_not_a_header():
    import watch_gateway as WG
    r = _Req(LEGACY)
    r.headers = {"X-Orchestra-Peer": "api", "User-Agent": "node"}
    assert WG._peer_is_api(r) is False, "no socket to read: never the API"


async def test_a_verified_sign_in_closes_the_card(gw, store, data):
    WG, calls = gw
    login(data, 10)
    rid = AW.file_card(store, "warning", "expiring", NOW + 36000)
    r = await WG.handle_auth_code(_Req(ADMIN_DEV, {"episode": "ep_1", "code": "abc"}))
    assert r.status == 200
    row = store.get(rid)
    assert row["status"] == "resolved_elsewhere" and "SIGNED IN again" in row["summary"]


# --------------------------------------------------------------------------- the card

def test_the_card_is_served_to_a_capable_client_and_a_notice_to_others(store):
    import watch_gateway as WG
    rid = AW.file_card(store, "outage", "expired", NOW)
    row = dict(store.get(rid))
    row["menu"] = json.loads(row["menu"])
    cap = WG._claude_auth_row(row, True)
    assert cap["menu"]["claude_auth"] == {"phase": "outage", "state": "expired",
                                          "refresh_expires_at": AW.CA._iso(NOW), "episode": None}
    assert cap["options"] == []
    old = WG._claude_auth_row(row, False)
    assert old["menu"]["read_only"] and old["options"] == [] and "dashboard" in old["menu"]["notice"]
    other = {"id": "x", "kind": None, "menu": {"options": [1]}}
    assert WG._claude_auth_row(other, False) is other
    req = _Req(None, caps="claude_auth, secret_form")
    assert WG.gate_menu_rows_for_client([row], req)[0]["menu"].get("claude_auth")
    assert WG.gate_menu_rows_for_client([row], _Req(None))[0]["menu"].get("read_only")


def test_a_tap_never_answers_the_sign_in_card(store):
    rid = AW.file_card(store, "warning", "expiring", NOW)
    assert store.record_answer(rid, "approve", None) is False
    assert store.get(rid)["status"] == "pending"
    assert store.resolve_server_card(rid, "claude_auth", "SIGNED IN") is True
    assert store.resolve_server_card(rid, "claude_auth", "SIGNED IN") is False, "only once, only while pending"
    other = store.create("dev", "Ship it?", "pane", options=["Yes", "No"])
    assert store.resolve_server_card(other, "claude_auth", "x") is False, "only that kind"


def test_an_answer_on_the_sign_in_card_is_423_in_words(store):
    import watch_gateway as WG
    rid = AW.file_card(store, "warning", "expiring", NOW)
    out = WG.apply_answer(store, rid, "approve")
    assert out["status"] == 423 and out["ok"] is False and "closes itself" in out["error"]
    assert store.get(rid)["status"] == "pending"


def test_one_open_card_at_a_time(store):
    a = AW.file_card(store, "warning", "expiring", NOW)
    b = AW.file_card(store, "outage", "expired", NOW)
    assert a == b and json.loads(store.get(a)["menu"])["claude_auth"]["phase"] == "outage"


# --------------------------------------------------------------------------- the watcher

def run(store, data, hours_left, at=NOW, probe=lambda env: False):
    sent = []
    did = AW.tick(store, now=at, probe=probe, send=lambda t: sent.append(t) or True)
    return did, sent


def cards(store):
    return [r for r in store.pending_to_notify() if r.get("kind") == "claude_auth"]


def test_quiet_warnings_card_at_72h_text_at_24h_and_2h_once_each(store, data):
    login(data, 100)
    assert run(store, data, 100) == ([], [])
    login(data, 100)
    did, sent = run(store, data, 0, at=NOW + 30 * 3600)          # 70 h left
    assert len(cards(store)) == 1 and sent == [], "72 h: a card only"
    did, sent = run(store, data, 0, at=NOW + 30 * 3600 + 120)
    assert sent == [] and len(cards(store)) == 1, "no repeat"
    did, sent = run(store, data, 0, at=NOW + 77 * 3600)          # 23 h left
    assert len(sent) == 1 and "runs out" in sent[0]
    assert run(store, data, 0, at=NOW + 78 * 3600)[1] == []
    did, sent = run(store, data, 0, at=NOW + 98.5 * 3600)        # 1.5 h left
    assert len(sent) == 1
    assert run(store, data, 0, at=NOW + 99 * 3600)[1] == []
    assert len(cards(store)) == 1


def test_texts_and_the_card_give_the_time_in_the_operators_zone_never_utc(store, data, monkeypatch):
    monkeypatch.delenv("ORCHESTRA_OPERATOR_TZ", raising=False)
    monkeypatch.delenv("ORCHESTRA_OPERATOR_LOCATION_FILE", raising=False)
    (data / "state" / "shaw-location.json").write_text('{"tz": "America/Cancun", "label": "Tulum"}')
    login(data, 20)
    did, sent = run(store, data, 20)
    want = datetime.fromtimestamp(NOW + 20 * 3600, ZoneInfo("America/Cancun")).strftime("%a %d %b %H:%M Tulum")
    assert len(sent) == 1 and want in sent[0] and "UTC" not in sent[0], sent
    summary = cards(store)[0]["summary"]
    assert want in summary and "UTC" not in summary, summary


def test_a_checkout_without_the_zone_lookup_still_warns_labelled(store, data, monkeypatch):
    monkeypatch.setitem(sys.modules, "limit_event", None)         # import limit_event now raises ImportError
    login(data, 20)
    did, sent = run(store, data, 20)
    want = datetime.fromtimestamp(NOW + 20 * 3600).astimezone()
    assert len(sent) == 1 and want.strftime("%a %d %b %H:%M ") + (want.strftime("%Z") or "local") in sent[0], sent


def test_a_late_first_look_sends_one_text_not_two(store, data):
    login(data, 1)
    did, sent = run(store, data, 1)
    assert len(sent) == 1 and len(cards(store)) == 1
    assert run(store, data, 1, at=NOW + 120)[1] == []


def test_expired_is_card_text_once_and_again_after_2h(store, data):
    login(data, -1)
    did, sent = run(store, data, -1)
    assert len(sent) == 1 and "run out" in sent[0]
    c = cards(store)
    assert len(c) == 1 and json.loads(c[0]["menu"])["claude_auth"]["phase"] == "outage"
    assert run(store, data, -1, at=NOW + 3600)[1] == []
    assert len(run(store, data, -1, at=NOW + 2 * 3600 + 1)[1]) == 1
    assert run(store, data, -1, at=NOW + 5 * 3600)[1] == [], "twice in all"


def test_signed_in_again_closes_the_card_and_resets(store, data):
    login(data, -1)
    run(store, data, -1)
    login(data, 30 * 24)                                         # someone signed in (phone or CLI)
    did, sent = run(store, data, 0, at=NOW + 600)
    assert cards(store) == [] and any("signed in again" in d for d in did) and sent == []


def test_a_failure_line_counts_only_when_the_probe_confirms(store, data, monkeypatch):
    log = data / "dream.log"
    log.write_text("...\nFailed to authenticate: OAuth session expired and could not be refreshed\n")
    monkeypatch.setenv("AUTH_WATCH_LOGS", str(log))
    login(data, 30 * 24)
    probes = []
    def probe(ok):
        return lambda env: probes.append(1) or ok
    did, sent = run(store, data, 0, at=NOW, probe=probe(False))
    assert cards(store) == [] and sent == [] and any("not an outage" in d for d in did) and len(probes) == 1
    for k in range(1, 6):                                       # a busy log: lines keep coming, none is a failure
        log.write_text(log.read_text() + f"working {k}\n")
        run(store, data, 0, at=NOW + k * (AW.PROBE_EVERY_S + 1), probe=probe(False))
    assert len(probes) == 1, "the old line in the tail is looked at once, never probed again"
    log.write_text(log.read_text() + "Please run /login\n")      # a NEW failure line
    did, sent = run(store, data, 0, at=NOW + 7 * (AW.PROBE_EVERY_S + 1), probe=probe(True))
    assert len(probes) == 2 and len(cards(store)) == 1 and len(sent) == 1


def test_a_new_line_inside_the_probe_window_waits_for_it(store, data, monkeypatch):
    log = data / "arturo.log"
    log.write_text("OAuth token has expired\n")
    monkeypatch.setenv("AUTH_WATCH_LOGS", str(log))
    login(data, 30 * 24)
    probes = []
    run(store, data, 0, at=NOW, probe=lambda env: probes.append(1) or False)
    log.write_text(log.read_text() + "OAuth token has expired\n")
    run(store, data, 0, at=NOW + 60, probe=lambda env: probes.append(1) or True)
    assert len(probes) == 1 and cards(store) == [], "at most one probe per 10 min"
    run(store, data, 0, at=NOW + AW.PROBE_EVERY_S + 1, probe=lambda env: probes.append(1) or True)
    assert len(probes) == 2 and len(cards(store)) == 1, "the line seen inside the window is probed when it opens"


def test_no_claude_login_on_the_host_is_left_alone(store, data):
    assert run(store, data, 0) == ([], [])
    assert cards(store) == []


def test_a_failed_text_is_tried_again_after_10_min_not_every_beat(store, data):
    login(data, 20)
    assert AW.tick(store, now=NOW, probe=lambda e: False, send=lambda t: False)
    sent = []
    AW.tick(store, now=NOW + 120, probe=lambda e: False, send=lambda t: sent.append(t) or True)
    assert sent == []
    AW.tick(store, now=NOW + AW.RETRY_S + 1, probe=lambda e: False, send=lambda t: sent.append(t) or True)
    assert len(sent) == 1
    AW.tick(store, now=NOW + 2 * AW.RETRY_S + 2, probe=lambda e: False, send=lambda t: sent.append(t) or True)
    assert len(sent) == 1


def test_a_bad_state_file_never_stops_the_watch(store, data):
    login(data, 20)
    (data / "state" / "auth-watch.json").write_text(json.dumps({"key": "x", "probe_at": "nope", "log_offsets": 3}))
    did, sent = run(store, data, 20)
    assert len(sent) == 1 and len(cards(store)) == 1
    (data / "state" / "auth-watch.json").write_text('{"key": "nan", "probe_at": "inf", "card": "nan"}')
    run(store, data, 20)                                  # "nan" parses as a float; int() of it would throw every beat


def _accepted_pair(connect):
    """A real loopback connection: (request double whose transport is the server side, cleanup). `connect(port)`
    makes the client side (this process, or a child)."""
    import socket
    srv = socket.socket(); srv.bind(("127.0.0.1", 0)); srv.listen(1)
    port = srv.getsockname()[1]
    child = connect(port)
    conn, _ = srv.accept()

    class _T:
        def get_extra_info(self, k):
            return {"peername": conn.getpeername(), "sockname": conn.getsockname()}.get(k)
    r = _Req(LEGACY)
    r.transport = _T()

    def done():
        conn.close(); srv.close()
        if child is not None:
            child.kill(); child.wait()
    return r, done


def test_the_api_peer_is_read_from_the_process_on_the_socket(tmp_path, monkeypatch):
    import os
    import socket
    import subprocess
    import watch_gateway as WG
    held = []
    r, done = _accepted_pair(lambda port: held.append(socket.create_connection(("127.0.0.1", port))))
    try:
        assert WG._peer_is_api(r) is False, "this test process is not the API"
    finally:
        done(); held[0].close()

    def child_at(path):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("import socket, sys, time\ns = socket.create_connection(('127.0.0.1', int(sys.argv[1])))\n"
                        "time.sleep(30)\n")
        return lambda port: subprocess.Popen([sys.executable, str(path), str(port)])

    real = tmp_path / "checkout" / "api" / "dist" / "server.js"
    copy = tmp_path / "elsewhere" / "api" / "dist" / "server.js"
    monkeypatch.setattr(WG, "_API_ENTRY", real)
    monkeypatch.setattr(WG, "_api_parent", lambda: os.getpid())      # the child's parent is this test process
    for path, want, why in ((real, True, "the checkout's own entry, under the same parent"),
                            (copy, False, "a file that only ends in api/dist/server.js")):
        r, done = _accepted_pair(child_at(path))
        try:
            assert WG._peer_is_api(r) is want, why
        finally:
            done()
    monkeypatch.setattr(WG, "_api_parent", lambda: 1)
    r, done = _accepted_pair(child_at(real))
    try:
        assert WG._peer_is_api(r) is False, "the real file started by someone else (another parent)"
    finally:
        done()
