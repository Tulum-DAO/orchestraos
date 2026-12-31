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
    ids.execute("CREATE TABLE canonical (root TEXT, generation_id INTEGER, tmux_session TEXT, status TEXT)")
    ids.execute("INSERT INTO canonical VALUES ('newseat', 1, 'newseat', 'online')")   # a seat registry.json lost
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
    _msg(c, "m15", "builder-g3x", "pm-demo", T % 14, subject="glob look-alike")             # GLOB-matches, not a gen
    _msg(c, "m16", "newseat", "builder", T % 15, subject="from a seat only the identity store knows")
    _msg(c, "t1", "builder", "pm-demo", "2026-12-29T09:00:00+00:00", subject="tie one")     # same created_at
    _msg(c, "t2", "builder", "pm-demo", "2026-12-29T09:00:00+00:00", subject="tie two")
    _msg(c, "s1", "builder", "pm-demo", "2026-12-28 09:00:00", subject="sqlite default stamp")  # space-separated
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
    assert _ids(out) == ["m13", "m10", "m09", "m08", "m07", "m06", "m05", "m02", "m01", "t2", "t1", "s1", "m14"]
    assert not {"m03", "m04", "m11", "m15", "m16"} & set(_ids(out))
    assert out["has_more"] is False and out["next_before"] is None


def test_an_ack_stamp_is_acked_whatever_the_status():
    assert AT.delivery("delivered", "2026-12-30T10:00:00+00:00", "{}") == "acked"
    assert AT.delivery("pending", None, "not json") == "pending"
    assert AT.delivery("archived", None, None) == "archived"
    assert AT.delivery("archived", None, None, "2026-12-30T10:00:00+00:00") == "delivered"
    assert AT.delivery("processing", None, '{"router_parked_at": "x"}') == "pending"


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


def test_ties_on_created_at_are_paged_by_id(box):
    first = AT.thread(box, ["builder", "pm-demo"], before="2026-12-29T09:30:00+00:00", limit=1)
    assert _ids(first) == ["t2"] and first["next_before"] == "2026-12-29T09:00:00+00:00|t2"
    second = AT.thread(box, ["builder", "pm-demo"], before=first["next_before"], limit=1)
    assert _ids(second) == ["t1"]
    third = AT.thread(box, ["builder", "pm-demo"], before=second["next_before"].replace("+", " "), limit=1)
    assert _ids(third) == ["s1"]                         # an unencoded "+" and a space-separated stamp both page on


def test_a_bare_stamp_cursor_excludes_rows_at_that_stamp(box):
    assert _ids(AT.thread(box, ["builder", "pm-demo"], before="2026-12-29T09:00:00+00:00", limit=1)) == ["s1"]


def test_a_row_id_the_cursor_cannot_carry_pages_on_by_its_stamp(box):
    c = sqlite3.connect(box / "state" / "tasks.db")
    _msg(c, "batch/odd id", "builder", "pm-demo", "2026-12-29T08:00:00+00:00", subject="caller-supplied id")
    c.commit()
    c.close()
    first = AT.thread(box, ["builder", "pm-demo"], before="2026-12-29T08:30:00+00:00", limit=1)
    assert _ids(first) == ["batch/odd id"] and first["next_before"] == "2026-12-29T08:00:00+00:00"
    assert _ids(AT.thread(box, ["builder", "pm-demo"], before=first["next_before"], limit=1)) == ["s1"]


def test_a_seat_only_the_identity_store_knows_is_a_seat(box):
    assert _ids(AT.thread(box, ["newseat", "builder"], limit=5)) == ["m16"]


@pytest.mark.parametrize("who", ["lineage-daemon", "shaw", "stray-cron"])
def test_a_thread_is_only_between_registered_seats(box, who):
    with pytest.raises(ValueError, match="not an agent"):
        AT.thread(box, ["builder", who])


def test_a_process_report_is_never_served_whole():
    row = {"id": "x", "from_agent": "stray-cron", "to_agent": "builder", "type": "notice", "subject": "[TICK] beat",
           "body": "internal report", "priority": "low", "status": "delivered", "metadata": "{}",
           "created_at": "2026-12-30T10:00:00+00:00", "delivered_at": None, "acknowledged_at": None}
    out = AT._row_out(row, {"builder"})
    assert out["body"] is None and out["body_hidden"] == "machine" and out["collapsed"] is True
    assert out["readable_line"] == "stray-cron · beat"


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
    assert AT.readable_line("lineage-daemon", "[WAL DELTA] hydrate from builder blue", "", "machine", False) == \
        "lineage-daemon · hydrate from builder blue"


def test_sender_kind_follows_the_dashboards_rule(box):
    assert AT.sender_kind("anyone", None) == "seat" and AT.sender_kind("", None) == "seat"
    assert AT.sender_kind("lineage-daemon", None) == "machine"
    seats = AT.registry_seats(box)
    assert AT.sender_kind("builder-g7", seats) == "seat" and AT.sender_kind("stray-cron", seats) == "machine"
    assert AT.sender_kind("shaw", seats) == "person" and AT.sender_kind("newseat", seats) == "seat"
    assert AT.sender_kind("foo", {"foo-g3"}) == "machine"       # a key's base is not itself a seat (as in the TS)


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
    assert got[("builder", "pm-demo")] == 12      # m01,m02,m05..m10,m13,t1,t2,s1 (m14 is outside 72 h; m15 a stray)
    assert ("builder", "lineage-daemon") not in got and ("builder", "builder") not in got
    assert [(p["a"], p["b"]) for p in out["pairs"]][:2] == [("builder", "newseat"), ("builder", "pm-demo")]
    assert out["pairs"][1]["last_at"] == "2026-12-30T10:13:00+00:00"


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


def test_agents_survive_agent_thread_failing_to_import(box, monkeypatch):
    monkeypatch.setitem(sys.modules, "agent_thread", None)          # import agent_thread -> ImportError
    monkeypatch.setattr(G, "_pending_cards_by_author", lambda: {"builder": 1})
    rows = [{"id": "builder", "state": "idle"}]
    G._stamp_chips(rows, {})
    G._stamp_org(rows, REGISTRY["agents"])
    assert rows[0]["chip"] and "pending_cards" not in rows[0] and "parent" not in rows[0]


def test_a_numeric_tier_does_not_cost_the_org_fields(box):
    reg = dict(REGISTRY["agents"], odd={"tier": 1, "reports_to": "gm"})
    org = AT.org_fields(box, reg)
    assert org["odd"]["role_title"] == "1" and org["builder"]["project"]["slug"] == "demo"


def test_org_meta_comes_from_the_seats_own_record_not_a_stale_generation(box):
    stale = {"tier": "T2", "lineage_root": "gm", "role": "stale", "runtime": "service", "status": "parked"}
    reg = {"gm-g40": stale, **REGISTRY["agents"]}       # an old gen, parked not retired (as live), before the bare key
    reg["helper-g1"] = {"lineage_root": "helper2", "machine": "external", "status": "retired",
                        "retired_at": "2026-12-01T00:00:00Z"}
    reg["helper-g2"] = {"lineage_root": "helper2", "tier": "T2", "reports_to": "builder", "status": "online"}
    org = AT.org_fields(box, reg)
    assert org["gm"]["external"] is False and org["gm"]["role"] is None and org["gm"]["leadership"] is True
    assert org["helper2"]["external"] is False and org["helper2"]["role_title"] == "T2"   # live gen beats a retired one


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


def test_route_pairs(gw, monkeypatch):
    import datetime as dt
    monkeypatch.setattr(AT, "_now", lambda: dt.datetime(2026, 12, 30, 12, 0, tzinfo=dt.timezone.utc))
    st, body = _call("/agent-thread/pairs?hours=72")
    assert st == 200 and body["ok"] is True
    assert ("builder", "pm-demo") in [(p["a"], p["b"]) for p in body["pairs"]]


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
