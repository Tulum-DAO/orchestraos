"""Which seats are working on what, said truly (call 12-13, from the watch: "which agents are working on what right now").

Four misses on that call: (1) list_agents called every idle seat RUNNING, in registry order, capped at 25 lines, so a
seat that really was working fell past the cap and the answer was "almost all idle"; (2) the manager's task was read
off its pane, where a reaper notice had just landed, instead of its own latest order; (3) that notice's rotation words
(parked, predecessor, swap) reached the owner; (4) "avatar dev" spoken as two words did not find the seat avatar-dev.
All synthetic: no live store, pane or registry is read."""
import importlib.util
import pathlib
import sqlite3

from services.arturo.conftest import as_fleet


def _load_proxy():
    spec = importlib.util.spec_from_file_location("arturo_proxy_seat_status",
                                                  pathlib.Path("services/arturo/arturo-proxy.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return as_fleet(mod)


def _rows(n_idle=40):
    rows = [{"agent_id": "boss", "tier": "T0", "role": "manager", "always_on": True}]
    rows += [{"agent_id": f"idle-{i}", "tier": "T1", "role": "agent"} for i in range(n_idle)]
    rows += [{"agent_id": "pm-cal", "tier": "T1", "role": "pm"},
             {"agent_id": "face-dev", "tier": "T2", "role": "worker", "reports_to": "boss"}]
    return rows


def _states():
    st = {f"idle-{i}": {"state": "idle", "state_age_s": 14, "hook_event": "Stop", "hook_age_s": 3 * 3600}
          for i in range(40)}                 # state_age_s is reset by redraws: never the activity clock
    st.update({"boss": {"state": "idle", "state_age_s": 15, "hook_event": "Stop", "hook_age_s": 25},   # between turns
               "pm-cal": {"state": "idle", "state_age_s": 16, "hook_event": "Stop", "hook_age_s": 110},
               "face-dev": {"state": "thinking", "state_age_s": 112, "hook_event": "PreToolUse", "hook_age_s": 3}})
    return st


# ---- 1. the working set ---------------------------------------------------------------------------------------------

def test_a_working_seat_is_never_cut_by_the_cap():
    mod = _load_proxy()
    rows = _rows()
    out = mod._list_agents_text(rows, {r["agent_id"] for r in rows}, set(), detect=_states().get, orders=lambda ids: {})
    listed = out.split("\n")[1:mod.LIST_AGENTS_MAX_LINES + 1]
    assert any(l.strip().startswith("face-dev:") for l in listed), out          # was past the cap, in registry order
    assert listed[0].strip().startswith("face-dev:") and "working now" in listed[0], out


def test_between_turns_is_not_called_idle():
    mod = _load_proxy()
    rows = _rows()
    out = mod._list_agents_text(rows, {r["agent_id"] for r in rows}, set(), detect=_states().get, orders=lambda ids: {})
    boss = next(l for l in out.splitlines() if l.strip().startswith("boss:"))
    assert "active 1 min ago" in boss and "idle" not in boss, boss
    first = out.splitlines()[0]
    assert "1 working now" in first and "2 active in the last 15 min" in first and "40 idle" in first, first


def test_working_seats_carry_their_latest_order():
    mod = _load_proxy()
    rows = _rows()
    orders = {"boss": "latest order: weekend report Fri-Sun, excluding the calendar items (to scribe, 2 min ago)"}
    out = mod._list_agents_text(rows, {r["agent_id"] for r in rows}, set(), detect=_states().get,
                                orders=lambda ids: {a: orders[a] for a in ids if a in orders})
    boss = next(l for l in out.splitlines() if l.strip().startswith("boss:"))
    assert "weekend report Fri-Sun" in boss, boss


def test_latest_order_is_the_seats_own_mail_never_daemon_noise(tmp_path):
    mod = _load_proxy()
    db = tmp_path / "tasks.db"
    c = sqlite3.connect(db)
    c.execute("CREATE TABLE messages (id TEXT, type TEXT, from_agent TEXT, to_agent TEXT, subject TEXT, created_at TEXT)")
    c.executemany("INSERT INTO messages VALUES (?,?,?,?,?,?)", [
        ("1", "task", "boss", "scribe", "Owner: weekend report Fri-Sun, excluding the calendar items",
         "2027-01-15T08:00:00+00:00"),
        ("2", "status", "boss", "boss", "promoted: boss swap 825", "2027-01-15T08:01:00+00:00"),      # rotation
        ("3", "alert", "fallback-reaper", "boss", "parking pm-cal predecessor 'pm-cal-gen1' in 10 min (swap 829)",
         "2027-01-15T08:02:00+00:00"),
        ("4", "reply", "boss", "lineage-daemon", "re: [WAL DELTA] hydrate", "2027-01-15T08:03:00+00:00"),
    ])
    c.commit()
    c.close()
    got = mod._latest_orders(["boss", "pm-cal"], db=str(db), now=_ts("2027-01-15T08:04:00+00:00"))
    assert got["boss"].startswith("latest order: Owner: weekend report Fri-Sun"), got
    assert "(to scribe, 4 min ago)" in got["boss"], got
    assert "pm-cal" not in got, got                                           # a reaper alert is not its order


def _ts(iso):
    from datetime import datetime
    return datetime.fromisoformat(iso).timestamp()


# ---- 2/3. no daemon mail, no rotation words ---------------------------------------------------------------------------

PANE = """● Asked scribe for the weekend report (everything outside the calendar items).
[MSG from fallback-reaper | high] fallback-reaper: parking pm-cal predecessor 'pm-cal-gen1' in 10 min (swap 829)
● Noted; routine.
[MSG from identity-store | critical] [PROMOTE] you are canonical — verify against the DB
● Card filed for the outage."""


def test_a_pane_loses_machine_notices_and_rotation_words():
    mod = _load_proxy()
    out = mod._strip_fleet_noise(PANE)
    assert "weekend report" in out and "Card filed" in out, out
    for word in ("parking", "predecessor", "swap 829", "PROMOTE", "fallback-reaper", "identity-store"):
        assert word not in out, (word, out)


def test_the_inbox_view_drops_daemon_mail():
    mod = _load_proxy()
    msgs = [{"status": "pending", "from_agent": "fallback-reaper", "type": "alert", "subject": "parking x"},
            {"status": "pending", "from_agent": "lineage-daemon", "type": "lineage_hydrate", "subject": "[WAL DELTA]"},
            {"status": "pending", "from_agent": "boss", "type": "task", "subject": "Real work"}]
    kept = [m for m in msgs if not mod._is_fleet_noise(m)]
    assert [m["subject"] for m in kept] == ["Real work"]


def test_the_prompt_and_tools_say_one_continuous_agent():
    mod = _load_proxy()
    descs = {t["function"]["name"]: t["function"]["description"] for t in mod.TOOLS}
    for name in ("list_agents", "get_agent_output"):
        assert "one continuous agent" in descs[name], descs[name]
    assert "ONE continuous agent" in mod.ROTATION_RULE and "parked" in mod.ROTATION_RULE


# ---- 4. seat names said aloud -----------------------------------------------------------------------------------------

def test_a_spoken_seat_name_finds_the_seat():
    mod = _load_proxy()
    known = {"avatar-dev", "pm-cal", "boss", "avatar-dev-gen3"}
    for said in ("avatar-dev", "Avatar dev", "avatar dash dev", "Avatar_Dev", "avatar  -  dev", "AvatarDev"):
        assert mod._resolve_seat(said, known) == "avatar-dev", said
    assert mod._resolve_seat("pm cal", known) == "pm-cal"
    assert mod._resolve_seat("nobody", known) == "nobody"                    # unknown: passed through, never a guess


def test_an_open_turn_between_tool_calls_counts_as_working():
    mod = _load_proxy()
    rows = _rows()
    st = _states()
    st["pm-cal"] = {"state": "idle", "state_age_s": 9, "hook_event": "PostToolUse", "hook_age_s": 40}
    out = mod._list_agents_text(rows, {r["agent_id"] for r in rows}, set(), detect=st.get, orders=lambda ids: {})
    pm = next(l for l in out.splitlines() if l.strip().startswith("pm-cal:"))
    assert "working now (between tool calls)" in pm, pm
    assert "2 working now" in out.splitlines()[0], out.splitlines()[0]


# ---- spoken rotation phrases (gm: narrow guard, logged) ---------------------------------------------------------------
from services.arturo import voice_guards as vg  # noqa: E402

SAID = ("That's a routine handoff, not something broken. The Glenn manager rolled over to a fresh generation at 4 PM, "
        "so the old seat gets parked and the new one picks up. The manager is writing the weekend report.")


def test_rotation_sentences_are_dropped_and_the_rest_kept():
    out, dropped = vg.strip_rotation_phrases(SAID)
    assert out == "That's a routine handoff, not something broken. The manager is writing the weekend report.", out
    assert len(dropped) == 1


def test_the_guard_is_narrow():
    for fine in ("I parked the car outside.", "Generation of the report is done.", "The new seating chart is up.",
                 "It swapped the order of two lines."):
        assert vg.strip_rotation_phrases(fine) == (fine, []), fine


def test_a_reply_that_is_all_rotation_talk_is_never_empty():
    out, dropped = vg.strip_rotation_phrases("Its predecessor is being parked.")
    assert out == vg.ROTATION_FALLBACK and dropped


def test_the_typed_turn_reply_is_guarded(caplog):
    mod = _load_proxy()
    with caplog.at_level("WARNING"):
        out = mod._guard_rotation(SAID, "text-turn")
    assert "parked" not in out and "fresh generation" not in out
    assert any("ROTATION-PHRASE dropped (text-turn)" in r.message for r in caplog.records)


def test_the_prompt_fixture_carries_the_rule():
    mod = _load_proxy()
    fx = pathlib.Path("services/arturo/fixtures/context_files/voice_fleet.txt").read_text()
    assert mod.ROTATION_RULE in fx


def test_orders_read_many_seats_inside_the_deadline(tmp_path):
    # live store 12-13: one IN (...) query over 12 seats took 1.7 s and the 0.5 s deadline cut it to nothing
    mod = _load_proxy()
    db = tmp_path / "tasks.db"
    c = sqlite3.connect(db)
    c.execute("CREATE TABLE messages (id TEXT, type TEXT, from_agent TEXT, to_agent TEXT, subject TEXT, created_at TEXT)")
    c.execute("CREATE INDEX idx_messages_from ON messages(from_agent, created_at)")
    c.executemany("INSERT INTO messages VALUES (?,?,?,?,?,?)",
                  ((str(i), "task", f"seat-{i % 300}", "other", f"work {i}", f"2027-01-15T0{i % 8}:00:00+00:00")
                   for i in range(60000)))
    c.commit()
    c.close()
    got = mod._latest_orders([f"seat-{i}" for i in range(12)], db=str(db), now=_ts("2027-01-15T08:30:00+00:00"))
    assert len(got) == 12, got


def test_the_dashboard_row_is_the_status_source(tmp_path):
    # the per-seat screen detector timed out for 64 seats under load (12-13); the dashboard API holds every row
    import os
    mod = _load_proxy()
    now = _ts("2027-01-15T08:10:00+00:00")
    proj = tmp_path / ".claude" / "projects" / "-work-seat-a"
    proj.mkdir(parents=True)
    (proj / "sid-1.jsonl").write_text("{}")
    os.utime(proj / "sid-1.jsonl", (now - 120, now - 120))
    snap = {"kind": "idle", "since": "2027-01-15T08:09:58.000Z"}            # reset every snapshot: not the clock
    between = {"status": "idle", "session_id": "sid-1", "cwd": "/work/seat.a", "step": snap}
    unknown = {"status": "idle", "session_id": "sid-2", "cwd": "/work/seat.b", "step": snap}
    working = {"status": "working", "step": {"kind": "tool", "tool": "Bash", "since": "2027-01-15T08:09:50.000Z"}}
    assert mod._api_row_state(working, now, tmp_path)["state"] == "working"
    assert mod._api_row_state(between, now, tmp_path) == {"state": "idle", "hook_event": "Stop", "hook_age_s": 120.0}
    assert mod._api_row_state(unknown, now, tmp_path)["hook_age_s"] is None             # no transcript: no age said
    assert mod._api_row_state({"status": "stopped"}, now, tmp_path) == "stopped"
    assert mod._api_row_state({"status": "offline"}, now, tmp_path) is None
    assert mod._transcript_age({"session_id": "../../etc/x", "cwd": "/w"}, now, tmp_path) is None


def test_api_rows_are_keyed_by_id_and_a_malformed_reply_is_empty(monkeypatch):
    # codex r1: keyed by display name, a renamed seat missed its row; {"agents": 7} raised outside the guard
    import io
    import json as _json
    import urllib.request
    mod = _load_proxy()

    def serve(body):
        monkeypatch.setattr(urllib.request, "urlopen", lambda *a, **k: io.BytesIO(_json.dumps(body).encode()))
    serve({"agents": [{"id": "pm-cal", "name": "Calendar PM", "status": "working"},
                      {"id": 7, "status": "idle"}, "junk", {"name": "no-id"}]})
    assert list(mod._api_seat_rows()) == ["pm-cal"]
    for bad in ({"agents": 7}, {"agents": {"x": 1}}, 7, None, [["x"]]):
        serve(bad)
        assert mod._api_seat_rows() == {}, bad


def test_the_latest_order_survives_a_long_pane(monkeypatch):
    # codex r1: the pane trim ran after the order was prepended and cut it off
    mod = _load_proxy()
    monkeypatch.setattr(mod, "_run_on_machine", lambda *a, **k: (True, "x" * 50 + "\n" + ("line\n" * 2000), "vps"))
    monkeypatch.setattr(mod, "_known_seats", lambda: {"boss"})
    monkeypatch.setattr(mod, "_latest_orders", lambda ids, **k: {"boss": "latest order: weekend report (to scribe, 2 min ago)"})
    out = mod._as_turn({"principal": "fleet"}, mod.execute_tool, "get_agent_output", {"session_name": "boss"})
    assert "[boss's latest order: weekend report" in out, out[:300]
