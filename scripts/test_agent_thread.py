"""The read-only inter-agent thread and the /agents org fields (scripts/agent_thread.py; iOS spec 2026-12-30 §6.1,
§6.4.2). Hermetic: a scratch data dir with its own tasks.db, registry, projects and identity DB; the gateway's
ORCH_DIR and principal are patched to it."""
import asyncio
import json
import os
import re
import sqlite3
import sys
from pathlib import Path

import pytest
from aiohttp.test_utils import TestClient, TestServer

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import agent_thread as AT  # noqa: E402
import scripts.watch_gateway as G  # noqa: E402
from scripts.identity_store import seat_names as SN  # noqa: E402

MSG_COLS = ("id, conversation_id, task_id, parent_id, type, from_agent, to_agent, subject, body, priority, source, "
            "status, retry_count, max_retries, metadata, depends_on, gather_mode, tenant_id, created_at, attempted_at, "
            "delivered_at, acknowledged_at, archived_at, error")
REGISTRY = {"agents": {
    "gm": {"tier": "T0"},
    "pm-demo": {"tier": "T1", "reports_to": "gm"},
    "builder": {"tier": "T2", "reports_to": "pm-demo"},
    "builder-g3": {"tier": "T2", "reports_to": "pm-demo", "lineage_root": "builder"},
    "builder-gamma": {"tier": "T2", "reports_to": "gm"},
    "helper": {"tier": "T2", "reports_to": "builder"},
    "botsvc": {"tier": "T1", "runtime": "service", "role": "worker"},
    "remote": {"tier": "T1", "machine": "external"},
}}


def _msg(conn, mid, frm, to, at, subject="hello", body="words", status="acknowledged", acked=True, meta=None,
         type_="task"):
    conn.execute(f"INSERT INTO messages ({MSG_COLS}) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                 (mid, "c", None, None, type_, frm, to, subject, body, "high", "cli", status, 0, 5,
                  json.dumps(meta or {}), None, "gather_all", "shaw", at, None,
                  at if status in ("delivered", "acknowledged") else None, at if acked else None, None, None))


@pytest.fixture
def box(tmp_path, monkeypatch):
    st = tmp_path / "state"
    (st / "knowledge").mkdir(parents=True)
    (tmp_path / "registry.json").write_text(json.dumps(REGISTRY))
    (st / "knowledge" / "projects.json").write_text(json.dumps(
        {"demo": {"name": "Demo Project", "short_name": "Demo", "pm": "pm-demo"}}))
    ids = sqlite3.connect(st / "orchestra-registry.db")
    ids.executescript(SN.NAMES_SCHEMA)
    ids.execute("INSERT INTO seat_names(root, name, name_key, scope, is_current, set_at) VALUES ('builder','Bob','bob','demo',1,'t')")
    ids.commit()
    ids.close()
    c = sqlite3.connect(st / "tasks.db")
    c.execute(f"CREATE TABLE messages ({', '.join(col + ' TEXT' for col in MSG_COLS.split(', '))})")
    T = "2026-12-30T10:%02d:00+00:00"
    _msg(c, "m01", "builder", "pm-demo", T % 1, subject="re: re: Re: status")
    _msg(c, "m02", "pm-demo", "builder-g3", T % 2, subject="do the thing")                 # a generation alias
    _msg(c, "m03", "builder-gamma", "pm-demo", T % 3, subject="another seat entirely")     # LIKE 'builder-g%' bait
    _msg(c, "m04", "builder", "builder-g3", T % 4, subject="note to self")                 # self-mail
    _msg(c, "m05", "pm-demo", "builder", T % 5, body='{"machine": "payload"}', subject="")  # JSON body
    _msg(c, "m06", "pm-demo", "builder", T % 6, status="pending", acked=False, meta={"router_parked_at": "x"})
    _msg(c, "m07", "builder", "pm-demo", T % 7, status="pending", acked=False)
    _msg(c, "m08", "builder", "pm-demo", T % 8, status="dead_letter", acked=False)
    _msg(c, "m09", "builder", "pm-demo", T % 9, status="expired", acked=False)
    _msg(c, "m10", "builder", "pm-demo", T % 10, status="delivered", acked=False, body="x" * (AT.BODY_CAP + 5))
    _msg(c, "m11", "builder", "helper", T % 11, subject="chain hop")
    _msg(c, "m12", "lineage-daemon", "builder", T % 12, subject="[WAL DELTA] hydrate from builder blue")
    _msg(c, "m13", "pm-demo", "builder", T % 13, subject="", body="\n\nfirst real line\nsecond")
    _msg(c, "m14", "builder", "pm-demo", "2026-12-20T10:00:00+00:00", subject="old")       # outside a 72 h window
    c.commit()
    c.close()
    monkeypatch.setattr(G, "ORCH_DIR", tmp_path)
    return tmp_path


def _ids(out):
    return [m["id"] for m in out["messages"]]


# ---- the dashboard's sender rule stays one rule -------------------------------------------------------------

def _ts_set(name):
    ts = (HERE.parent / "api" / "src" / "lib" / "mailSenders.ts").read_text()
    block = re.search(rf"export const {name}: ReadonlySet<string> = new Set\(\[(.*?)\]\)", ts, re.S).group(1)
    return set(re.findall(r"'([^']+)'", block))


def test_sender_sets_match_the_dashboards():
    assert _ts_set("PERSON_SENDERS") == set(AT.PERSON_SENDERS)
    assert _ts_set("KNOWN_DAEMONS") == set(AT.KNOWN_DAEMONS)


# ---- thread ---------------------------------------------------------------------------------------------------

def test_a_pair_thread_is_both_seats_newest_first_with_aliases_and_no_bait(box):
    out = AT.thread(box, ["builder", "pm-demo"], limit=50)
    assert _ids(out) == ["m13", "m10", "m09", "m08", "m07", "m06", "m05", "m02", "m01", "m14"]
    assert "m03" not in _ids(out) and "m04" not in _ids(out) and "m11" not in _ids(out)
    assert out["has_more"] is False and out["next_before"] is None


def test_an_ack_stamp_is_acked_whatever_the_status():
    assert AT.delivery("delivered", "2026-12-30T10:00:00+00:00", "{}") == "acked"
    assert AT.delivery("pending", None, "not json") == "pending"
    assert AT.delivery("archived", None, None) == "archived"


def test_delivery_states(box):
    got = {m["id"]: m["delivery"] for m in AT.thread(box, ["builder", "pm-demo"], limit=50)["messages"]}
    assert got["m01"] == "acked" and got["m06"] == "held" and got["m07"] == "pending"
    assert got["m08"] == "failed" and got["m09"] == "expired" and got["m10"] == "delivered"


def test_paging_by_cursor_never_repeats_or_skips(box):
    seen, before = [], None
    while True:
        page = AT.thread(box, ["builder", "pm-demo"], before=before, limit=3)
        seen += _ids(page)
        if not page["has_more"]:
            break
        before = page["next_before"]
    assert seen == _ids(AT.thread(box, ["builder", "pm-demo"], limit=50))


def test_a_chain_takes_mail_among_any_of_its_agents(box):
    out = AT.thread(box, ["builder", "pm-demo", "helper"], limit=50)
    assert "m11" in _ids(out) and "m01" in _ids(out)


def test_json_bodies_are_hidden_and_long_bodies_capped(box):
    rows = {m["id"]: m for m in AT.thread(box, ["builder", "pm-demo"], limit=50)["messages"]}
    assert rows["m05"]["body"] is None and rows["m05"]["body_hidden"] == "json" and rows["m05"]["collapsed"] is True
    assert "payload" not in rows["m05"]["readable_line"]
    assert len(rows["m10"]["body"]) == AT.BODY_CAP and rows["m10"]["truncated"] is True


def test_readable_lines(box):
    rows = {m["id"]: m for m in AT.thread(box, ["builder", "pm-demo"], limit=50)["messages"]}
    assert rows["m01"]["readable_line"] == "Re: status"
    assert rows["m13"]["readable_line"] == "first real line"
    assert rows["m05"]["readable_line"] == "(no subject)"
    machine = AT.thread(box, ["builder", "lineage-daemon"], limit=50)["messages"]
    assert [(m["sender_kind"], m["collapsed"], m["readable_line"]) for m in machine] == [
        ("machine", True, "lineage-daemon · hydrate from builder blue")]


def test_sender_kind_without_a_registry_trusts_every_non_daemon(box):
    assert AT.sender_kind("anyone", None) == "seat"
    assert AT.sender_kind("lineage-daemon", None) == "machine"
    seats = AT.registry_seats(box)
    assert AT.sender_kind("builder-g7", seats) == "seat" and AT.sender_kind("stray-cron", seats) == "machine"
    assert AT.sender_kind("shaw", seats) == "person"


@pytest.mark.parametrize("args,why", [((None, None, None), "name two agents"), (("a", "a-g2", None), "different"),
                                      (("a", "b c", None), "characters"), ((None, None, ",".join("abcdefghi")),
                                                                           "at most")])
def test_bad_agent_lists_are_refused(args, why):
    with pytest.raises(ValueError, match=why):
        AT.parse_agents(*args)


def test_a_bad_cursor_is_refused(box):
    with pytest.raises(ValueError, match="before"):
        AT.thread(box, ["builder", "pm-demo"], before="'; DROP TABLE messages; --")


# ---- pairs ----------------------------------------------------------------------------------------------------

def test_pairs_are_seat_to_seat_unordered_and_windowed(box):
    out = AT.pairs(box, hours=72, now_iso="2026-12-30T12:00:00+00:00")
    got = {(p["a"], p["b"]): p["count"] for p in out["pairs"]}
    assert got[("builder", "pm-demo")] == 9                       # m01,m02,m05..m10,m13 (m14 is outside 72 h)
    assert ("builder", "lineage-daemon") not in got and ("builder", "builder") not in got
    assert out["pairs"][0]["last_at"] == "2026-12-30T10:13:00+00:00"


# ---- org fields -----------------------------------------------------------------------------------------------

def test_org_fields(box):
    org = AT.org_fields(box, REGISTRY["agents"])
    b = org["builder"]
    assert b["parent"] == "pm-demo" and b["project"] == {"slug": "demo", "label": "Demo", "name": "Demo Project"}
    assert b["display_name"] == "Bob" and b["full_name"] == "Demo · Bob"
    assert b["role_title"] == "T2" and b["leadership"] is False and b["external"] is False
    assert org["helper"]["project"]["slug"] == "demo"            # inherited two hops up reports_to
    assert org["pm-demo"]["role_title"] == "T1 PM" and org["pm-demo"]["role"] == "pm"
    assert org["gm"]["leadership"] is True and org["gm"]["project"] is None
    assert org["botsvc"]["external"] is True and org["remote"]["external"] is True
    assert org["builder-gamma"]["project"] is None and org["builder-gamma"]["parent"] == "gm"


def test_stamp_org_keys_by_root(box):
    rows = [{"id": "builder-g3", "root": "builder"}, {"id": "helper"}, {"id": "nobody"}, "junk"]
    AT.stamp_org(rows, box, REGISTRY["agents"])
    assert rows[0]["display_name"] == "Bob" and rows[1]["parent"] == "builder"
    assert "parent" not in rows[2]


def test_a_broken_identity_db_leaves_names_as_ids(box):
    (box / "state" / "orchestra-registry.db").write_bytes(b"not a database")
    org = AT.org_fields(box, REGISTRY["agents"])
    assert org["builder"]["display_name"] == "builder" and org["builder"]["project"]["slug"] == "demo"


def test_pending_cards_count_a_generations_cards_for_its_seat(box, monkeypatch):
    assert AT.pending_by_root({"builder-g3": 2, "builder": 1, "gm": 0}) == {"builder": 3, "gm": 0}
    monkeypatch.setattr(G, "_pending_cards_by_author", lambda: {"builder-g3": 2, "builder": 1})
    rows = [{"id": "builder-g3", "root": "builder", "state": "idle"}, {"id": "helper", "state": "idle"}]
    G._stamp_chips(rows, {})
    assert rows[0]["pending_cards"] == 3 and rows[1]["pending_cards"] == 0


def test_compute_agents_rows_carry_the_org_fields(box, monkeypatch):
    import types
    monkeypatch.setattr(G, "_agent_status", lambda: types.SimpleNamespace(get_agent_status=lambda s: {}))
    monkeypatch.setattr(G, "_tmux_session_names", lambda: ["builder", "pm-demo"])
    monkeypatch.setattr(G, "_live_voice_call", lambda: None)
    monkeypatch.setattr(G, "_reap_absent_instances", lambda *a: None)
    monkeypatch.setattr(G, "_pending_cards_by_author", lambda: {"builder": 1})
    for name in ("_stamp_recency_and_subagents", "_stamp_last_user_message", "_stamp_lineage"):
        monkeypatch.setattr(G, name, lambda *a, **k: None)
    rows = {r["id"]: r for r in G.compute_agents()}
    assert rows["builder"]["parent"] == "pm-demo" and rows["builder"]["project"]["slug"] == "demo"
    assert rows["builder"]["full_name"] == "Demo · Bob" and rows["builder"]["pending_cards"] == 1
    assert rows["pm-demo"]["role_title"] == "T1 PM"


# ---- gateway routes -------------------------------------------------------------------------------------------

READER = {"id": "dev-read", "label": "phone", "scopes": ["read"]}
MSG_ONLY = {"id": "dev-msg", "label": "x", "scopes": ["message"]}


def _call(path, token="read"):
    async def go():
        async with TestClient(TestServer(G.build_app())) as c:
            r = await c.get(path, headers={"Authorization": f"Bearer {token}"} if token else {})
            return r.status, await r.json()
    return asyncio.run(go())


@pytest.fixture
def gw(box, monkeypatch):
    monkeypatch.setattr(G, "resolve_principal", lambda request: {
        "Bearer read": READER, "Bearer msg": MSG_ONLY}.get(request.headers.get("Authorization", "")))
    return box


def test_route_serves_a_thread_to_a_read_device(gw):
    st, body = _call("/agent-thread?a=pm-demo&b=builder&limit=2")
    assert st == 200 and body["ok"] is True and body["agents"] == ["pm-demo", "builder"]
    assert [m["id"] for m in body["messages"]] == ["m13", "m10"] and body["has_more"] is True
    from urllib.parse import quote
    st, body2 = _call(f"/agent-thread?agents=pm-demo,builder&limit=2&before={quote(body['next_before'])}")
    assert st == 200 and [m["id"] for m in body2["messages"]] == ["m09", "m08"]
    st, raw = _call(f"/agent-thread?agents=pm-demo,builder&limit=2&before={body['next_before']}")   # "+" unencoded
    assert st == 200 and [m["id"] for m in raw["messages"]] == ["m09", "m08"]


def test_route_pairs(gw):
    st, body = _call("/agent-thread/pairs?hours=720")
    assert st == 200 and body["ok"] is True and {"a": "builder", "b": "pm-demo"} == {
        k: body["pairs"][0][k] for k in ("a", "b")}


@pytest.mark.parametrize("path,code", [("/agent-thread?a=builder", 400), ("/agent-thread?a=x&b=y&limit=lots", 400),
                                       ("/agent-thread?a=x&b=y&before=nope", 400),
                                       ("/agent-thread/pairs?hours=many", 400)])
def test_route_refusals(gw, path, code):
    st, body = _call(path)
    assert st == code and body["ok"] is False and body["error"]


def test_route_needs_the_read_scope(gw):
    assert _call("/agent-thread?a=pm-demo&b=builder", token="msg")[0] == 403
    assert _call("/agent-thread?a=pm-demo&b=builder", token=None)[0] == 401
    assert _call("/agent-thread/pairs", token="msg")[0] == 403


def test_capabilities_advertise_the_thread(gw):
    st, body = _call("/gateway/capabilities")
    assert st == 200 and "agent_thread" in body["features"]
