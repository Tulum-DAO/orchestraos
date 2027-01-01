"""scripts/away.py: the "While you were away" card's data (RFC 0002, gm msg_8a661e3c conditions)."""
import datetime as _dt
import json
import os
import re
import sqlite3
import sys
import time
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import away as A  # noqa: E402

T0 = 1_760_000_000.0          # an arbitrary "now - a while"


def no_secrets(_b):
    return None


def _iso(t):
    return A.iso(t)


@pytest.fixture
def data(tmp_path):
    d = tmp_path / "data"
    (d / "state" / "voice-calls").mkdir(parents=True)
    con = sqlite3.connect(d / "state" / "tasks.db")
    con.executescript("""
      CREATE TABLE approval_requests (id TEXT, from_agent TEXT, question TEXT, answer TEXT, status TEXT,
        created_at TEXT, answered_at TEXT, answer_surface TEXT, answered_by TEXT, answer_device TEXT);
      CREATE TABLE tasks (id TEXT, title TEXT, status TEXT, assigned_to TEXT, completed_at TEXT);
      CREATE TABLE messages (id TEXT, from_agent TEXT, to_agent TEXT, subject TEXT, created_at TEXT);
    """)
    con.commit(); con.close()
    return d


def _answer(d, rid, at, *, by="operator", surface="phone", device=None, agent="gm", answer="yes"):
    con = sqlite3.connect(d / "state" / "tasks.db")
    con.execute("INSERT INTO approval_requests VALUES (?,?,?,?,?,?,?,?,?,?)",
                (rid, agent, "ship it?", answer, "answered", _iso(at - 60), _iso(at), surface, by, device))
    con.commit(); con.close()


def _call(d, cid, started, *, ended=None, status="ended", users=("make the card start from my action",),
          summary="Agreed to spec it.", label=None, page="voice"):
    j = {"call_id": cid, "started_at": started, "status": status, "page": page, "summary": summary,
         "turns": [{"role": "user", "text": u, "ts": started + 1} for u in users]}
    if ended is not None:
        j["ended_at"] = ended
    if label:
        j["device_label"] = label
    p = d / "state" / "voice-calls" / f"{cid}.json"
    p.write_text(json.dumps(j))
    os.utime(p, (ended or started, ended or started))


def _ledger(d, at, target="gm", said="please fix the card", device=None, surface="phone"):
    with open(d / "state" / "operator-actions.jsonl", "a") as f:
        f.write(json.dumps({"kind": "message", "at": _iso(at), "target": target, "said": said,
                            "device": device, "surface": surface}) + "\n")


# ---- anchor ----------------------------------------------------------------------------------------

def test_no_action_at_all_is_a_null_anchor_not_an_error(data):
    out = A.build(data, [], [], scan=no_secrets)
    assert out["anchor"] is None and out["reason"] == "no_action_yet" and out["moved"] == []


@pytest.mark.parametrize("newest", ["answer", "call", "message"])
def test_each_source_wins_when_it_is_newest(data, newest):
    times = {"answer": T0, "call": T0, "message": T0}
    times[newest] = T0 + 100
    _answer(data, "apr_1", times["answer"])
    _call(data, "vc_1", times["call"] - 50, ended=times["call"])
    _ledger(data, times["message"])
    assert A.pick_anchor(data)["kind"] == newest


def test_a_tie_breaks_deterministically_answer_first(data):
    _answer(data, "apr_1", T0)
    _call(data, "vc_1", T0 - 10, ended=T0)
    _ledger(data, T0)
    assert A.pick_anchor(data)["kind"] == "answer"


def test_agent_cli_and_unstamped_answers_are_not_the_operator(data):
    _answer(data, "apr_self", T0 + 50, by="dev-seat")
    _answer(data, "apr_cli", T0 + 40, surface="agent_cli")
    _answer(data, "apr_null", T0 + 30, by=None)                # pre-R7d rows: cannot be taken as the operator
    _answer(data, "apr_me", T0)
    assert A.pick_anchor(data)["ref"] == "apr_me"


def test_a_call_with_no_user_words_is_not_an_anchor(data):
    _call(data, "vc_silent", T0, ended=T0 + 5, users=())
    assert A.pick_anchor(data) is None


# ---- device naming: never a guess -------------------------------------------------------------------

def test_answer_device_stamp_names_the_device(data):
    _answer(data, "apr_1", T0, device="d_9f:iPad")
    a = A.pick_anchor(data)
    assert a["device"] == "iPad" and a["device_source"] == "answer_device"


def test_legacy_fleet_token_answer_names_no_device(data):
    _answer(data, "apr_1", T0, device=None)
    a = A.pick_anchor(data)
    assert a["device"] is None and a["device_source"] == "none"


def test_a_call_without_a_label_states_the_channel_only(data):
    _call(data, "vc_1", T0, ended=T0 + 30, page="phone")
    a = A.pick_anchor(data)
    assert a["device"] is None and a["device_source"] == "channel" and a["surface"] == "phone"


def test_a_call_with_a_label_names_it(data):
    _call(data, "vc_1", T0, ended=T0 + 30, label="iPad")
    a = A.pick_anchor(data)
    assert a["device"] == "iPad" and a["device_source"] == "label"


# ---- outcome ---------------------------------------------------------------------------------------

def test_voice_outcome_comes_from_the_journal(data):
    _call(data, "vc_1", T0, ended=T0 + 30, status="ended", summary="Agreed to spec it.")
    out = A.build(data, [], [], scan=no_secrets)
    assert out["anchor"]["outcome"]["state"] == "done"
    assert out["anchor"]["outcome"]["summary"] == "Agreed to spec it."


def test_a_live_call_is_working(data):
    _call(data, "vc_1", T0, status="live")
    assert A.build(data, [], [], scan=no_secrets)["anchor"]["outcome"]["state"] == "working"


def _anchor_msg(data):
    _ledger(data, T0, target="gm")
    return A.pick_anchor(data)


def test_outcome_waiting_on_you_when_the_target_asked_after(data):
    a = _anchor_msg(data)
    cards = [{"id": "apr_new", "from_agent": "gm", "question": "which one?", "created_at": _iso(T0 + 10)}]
    assert A.outcome(a, [{"id": "gm", "state": "idle"}], cards)["state"] == "waiting_on_you"


def test_outcome_working_done_unknown(data):
    a = _anchor_msg(data)
    assert A.outcome(a, [{"id": "gm", "state": "working"}], [])["state"] == "working"
    assert A.outcome(a, [{"id": "gm", "state": "idle", "last_used_ts": T0 + 5}], [])["state"] == "done"
    assert A.outcome(a, [{"id": "gm", "state": "idle", "last_used_ts": T0 - 5}], [])["state"] == "unknown"
    assert A.outcome(a, [], [])["state"] == "unknown"           # the agent is gone


# ---- moved since -------------------------------------------------------------------------------------

def test_moved_lists_only_events_after_the_anchor(data):
    con = sqlite3.connect(data / "state" / "tasks.db")
    con.execute("INSERT INTO tasks VALUES ('t1','old task','done','dev','2025-10-09 08:00:00')")
    con.execute("INSERT INTO tasks VALUES ('t2','new task','done','dev',?)",
                (A._dt.datetime.fromtimestamp(T0 + 20, A._dt.timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),))
    con.execute("INSERT INTO messages VALUES ('m1','gm','operator','status update',?)", (_iso(T0 + 30),))
    con.execute("INSERT INTO messages VALUES ('m0','gm','operator','before',?)", (_iso(T0 - 30),))
    con.commit(); con.close()
    cards = [{"id": "apr_a", "from_agent": "dev", "question": "q", "created_at": _iso(T0 + 40)},
             {"id": "apr_b", "from_agent": "dev", "question": "older", "created_at": _iso(T0 - 40)}]
    moved = A.moved_since(data, T0, cards)
    assert [m["kind"] for m in moved] == ["card", "message", "task_done"]


def test_down_now_is_registered_agent_seats_and_never_counted_as_moved(data):
    (data / "registry.json").write_text(json.dumps({"agents": {"svc": {"runtime": "service"},
                                                                "svc2": {"runtime": "service"},
                                                                "old": {"runtime": "claude", "status": "retired"}}}))
    agents = [{"id": "seat", "state": "crashed"}, {"id": "seat2", "state": "stopped"},
              {"id": "svc", "state": "stopped"},                 # a registered service seat: never down
              {"id": "svc2", "state": "crashed"},                # ... even when the scan says crashed
              {"id": "old", "state": "stopped"},                 # a retired seat's leftover pane: not down
              {"id": "proxy", "state": "stopped", "unregistered": True}, {"id": "w", "state": "working"}]
    assert [d["agent"] for d in A.down_now(data, agents)] == ["seat", "seat2"]
    assert A.moved_since(data, T0, []) == []           # no crash time: not news since the anchor
    _ledger(data, T0)
    out = A.build(data, agents, [], scan=no_secrets)
    assert out["moved_count"] == 0 and [d["agent"] for d in out["down_now"]] == ["seat", "seat2"]


def test_a_rotation_is_never_a_thing_that_moved(data):
    """gm 12-02 (msg_32df34ff): the live card told Shaw "gm moved to generation 156". A rotation is invisible to him
    (one continuous chat, Shaw 10-29/11-20): never an item, never a word of the summary, on either card."""
    con = sqlite3.connect(data / "state" / "orchestra-registry.db")
    con.execute("CREATE TABLE generations (root TEXT, generation INT, promoted_at TEXT)")
    con.execute("INSERT INTO generations VALUES ('gm', 104, ?)", (_iso(T0 + 5),))
    con.commit(); con.close()
    _ledger(data, T0, target="gm", said="gm, fix it")
    assert A.moved_since(data, T0, []) == []
    for card in (A.build(data, [], [], scan=no_secrets), A.build(data, [], [], scan=no_secrets, agent="gm")):
        assert card["moved_count"] == 0 and card["moved"] == []
        assert not re.search(r"generation|gen\s*\d|rotat|swap|promot", json.dumps(card["summary"]), re.I)


# one per _LINEAGE branch, in the fleet's own wording (rotate_agent.py, promote_successor.py, the lineage daemon)
LINEAGE = ["gm moved to generation 156", "You are the newly promoted CANONICAL agent 'gm' (Generation 157)",
           "PROMOTED gm-g156 -> gm-g157", "promoted: orchestraos-builder swap 704", "[WAL DELTA] hydrate from gm blue",
           "blue-green swap done", "bg-hydrate ran", "hydrate digest for gm", "[LINEAGE INIT] readback",
           "[ROTATION] You were RETIRED", "[PROMOTE] you are canonical", "reincarnation of gm",
           "predecessor seat retired", "gm rotated to a new generation", "rotation complete for gm-g157"]
# real client work that shares a word (r1 BLOCKER, r2 BLOCKER): never dropped
WORK = ["Rotate the API keys: done", "API key rotation complete", "Log rotation done", "Promoted v2.3 -> prod",
        "hydrate from localStorage on load", "Swap 404 page design", "Apple Pencil gen 2",
        "Fix hydration mismatch on the home page", "Swap 2 hero images", "Prewarm the CDN cache before launch",
        "Spring promotion for Green Valley is live", "Promoted the new page and fixed its canonical tag"]


@pytest.mark.parametrize("text", LINEAGE)
def test_the_fleets_lineage_wording_is_lineage(text):
    assert A.is_lineage(text)


def test_an_item_that_only_reports_a_rotation_is_dropped_and_real_work_stays(data):
    con = sqlite3.connect(data / "state" / "tasks.db")
    for i, subj in enumerate(LINEAGE + WORK):
        con.execute("INSERT INTO messages VALUES (?,?,?,?,?)", (f"m{i}", "pm-x", "operator", subj, _iso(T0 + 10 + i)))
    for tid, title, who, dt in [("t1", "gm moved to generation 81", "gm", 60),
                                ("t2", "Ship the next generation of the app", "gm", 61),
                                ("t3", "Fix the parser", "gm-gen6", 62)]:
        con.execute("INSERT INTO tasks VALUES (?,?,?,?,?)", (tid, title, "done", who, _iso(T0 + dt)))
    con.commit(); con.close()
    texts = [m["text"] for m in A.moved_since(data, T0, [_card(data, "apr_r", "gm-g5", T0 + 70)])]
    assert sorted(texts) == sorted(["gm asks: gm-g5 needs you", "Done: Ship the next generation of the app (gm)",
                                    "Done: Fix the parser (gm)",   # a generation's session name shows as the seat
                                    *[f"pm-x: {w}" for w in WORK]])


def test_the_fleet_card_names_the_seat_and_finds_its_cards_under_any_name(data):
    """r2: the fleet card's anchor, items and outcome name the seat (its ledger target is gm-g5), never a generation."""
    _ledger(data, T0, target="gm-g5", said="gm, fix it")
    con = sqlite3.connect(data / "state" / "tasks.db")
    con.execute("INSERT INTO messages VALUES (?,?,?,?,?)", ("m1", "gm-g5", "operator", "Fixed it", _iso(T0 + 10)))
    con.commit(); con.close()
    fleet = A.build(data, [{"id": "gm", "state": "working"}], [_card(data, "apr_g", "gm-g5", T0 + 20)], scan=no_secrets)
    assert fleet["anchor"]["target"] == "gm"
    out = fleet["anchor"]["outcome"]
    assert (out["state"], out["link"]) == ("waiting_on_you", "/approvals/apr_g")
    assert sorted(m["text"] for m in fleet["moved"]) == ["gm asks: gm-g5 needs you", "gm: Fixed it"]


def test_a_cached_or_brain_summary_that_speaks_of_a_rotation_is_never_served(data):
    _ledger(data, T0, target="gm", said="gm, fix it")
    aid = A.build(data, [], [], scan=no_secrets, agent="gm")["anchor"]["id"]
    # a summary cached before this fix, for the same moved count
    path = data.joinpath(*A.SUMMARY_DIR) / f"{aid}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"moved_count": 0, "text": "gm moved to generation 156.", "source": "brain"}))
    assert "generation" not in A.build(data, [], [], scan=no_secrets, agent="gm")["summary"]["text"]
    assert A.store_summary(data, aid, 0, "gm moved to generation 157.", "brain", scan=no_secrets) is False


# ---- summary cache -----------------------------------------------------------------------------------

def test_summary_is_cached_per_anchor_and_rewritten_when_the_count_changes(data):
    _ledger(data, T0)
    calls = []
    first = A.build(data, [], [], scan=no_secrets, write_brain=lambda aid, m: calls.append(aid))
    assert first["summary"]["source"] == "rules" and len(calls) == 1
    A.store_summary(data, first["summary"]["anchor_id"], 0, "A brain wrote this.", "brain", scan=no_secrets)
    again = A.build(data, [], [], scan=no_secrets, write_brain=lambda aid, m: calls.append(aid))
    assert again["summary"] == {**again["summary"], "text": "A brain wrote this.", "source": "brain"}
    assert len(calls) == 1                                       # a hit asks no brain
    cards = [{"id": "apr_x", "from_agent": "dev", "question": "q", "created_at": _iso(T0 + 9)}]
    changed = A.build(data, [], cards, scan=no_secrets, write_brain=lambda aid, m: calls.append(aid))
    assert changed["summary"]["source"] == "rules" and len(calls) == 2


def test_a_new_anchor_is_a_new_cache_entry(data):
    _ledger(data, T0)
    a1 = A.build(data, [], [], scan=no_secrets)["summary"]["anchor_id"]
    _ledger(data, T0 + 60, said="second ask")
    a2 = A.build(data, [], [], scan=no_secrets)["summary"]["anchor_id"]
    assert a1 != a2


def test_text_that_looks_like_a_secret_is_never_stored_or_served(data):
    _ledger(data, T0, said="token sk-live-THISLOOKSSECRET")
    scan = lambda b: "secret" if b"sk-live" in b else None
    out = A.build(data, [], [], scan=scan)
    assert out["anchor"]["said"] is None
    assert A.store_summary(data, "a_x", 0, "has sk-live-123", "brain", scan=scan) is False
    assert not (data / "state" / "away-summary" / "a_x.json").exists()


def test_a_broken_scanner_lets_nothing_through(data):
    def boom(_b):
        raise RuntimeError("scanner down")
    assert A._safe("anything", boom) is None


# ---- screen anchor + presence ------------------------------------------------------------------------

def test_screen_anchor_without_any_signal_is_null_with_a_reason(data):
    out = A.build(data, [], [], mode="screen", scan=no_secrets)
    assert out["anchor"] is None and out["reason"] == "no_presence_yet"


def test_screen_anchor_uses_presence_and_surface_never_last_seen(data):
    (data / "state" / "devices").mkdir()
    (data / "state" / "devices" / "d1.json").write_text(json.dumps({"last_seen": _iso(T0 + 999)}))
    (data / "state" / "arturo").mkdir()
    (data / "state" / "arturo" / "active-surface.json").write_text(json.dumps({"devices": {
        "ios": {"route": "/agents", "updated_at": T0 + 10},
        "watch": {"route": None, "updated_at": T0 + 500}}}))      # null route = backgrounded: not on screen
    A.record_presence(data, "web:c1", label="Chrome on macOS", surface="web", now=T0 + 5)
    a = A.pick_anchor(data, "screen")
    assert a["ref"] == "surface:ios" and a["at"] == T0 + 10


def test_presence_is_debounced_and_stores_only_label_surface_time(data):
    assert A.record_presence(data, "dev:d1", label="iPhone", surface="phone", now=T0) is True
    assert A.record_presence(data, "dev:d1", label="iPhone", surface="phone", now=T0 + 30) is False
    assert A.record_presence(data, "dev:d1", label="iPhone", surface="phone", now=T0 + 61) is True
    row = json.loads((data / "state" / "away-presence.json").read_text())["dev:d1"]
    assert set(row) == {"label", "surface", "foreground_at"}


# ---- operator-actions ledger (gm msg_71cd9caa) -------------------------------------------------------

def test_ledger_row_is_cut_scanned_and_0600(data):
    long = "please " * 60
    row = A.record_message(data, "gm", long, device="d_1:iPhone", surface="phone", scan=no_secrets, now=T0)
    assert len(row["said"]) <= A.SAID_MAX and row["device"] == "d_1:iPhone"
    p = data / "state" / "operator-actions.jsonl"
    assert oct(p.stat().st_mode & 0o777) == "0o600"
    assert A.pick_anchor(data)["kind"] == "message"


def test_ledger_stores_a_flagged_excerpt_as_null_never_in_part(data):
    scan = lambda b: "secret" if b"ghp_" in b else None
    row = A.record_message(data, "gm", "use ghp_abcdefabcdef please", scan=scan, now=T0)
    assert row["said"] is None
    assert "ghp_" not in (data / "state" / "operator-actions.jsonl").read_text()


def test_ledger_rotates_at_the_cap_keeping_one(data, monkeypatch):
    monkeypatch.setattr(A, "LEDGER_MAX_BYTES", 200)
    for i in range(10):
        A.record_message(data, "gm", f"message {i} " + "x" * 40, scan=no_secrets, now=T0 + i)
    p = data / "state" / "operator-actions.jsonl"
    assert p.stat().st_size < 400 and (data / "state" / "operator-actions.jsonl.1").exists()
    assert not (data / "state" / "operator-actions.jsonl.1.1").exists()
    assert A.pick_anchor(data)["said"].startswith("message 9")


def test_no_other_shipped_file_reads_the_ledger():
    import subprocess
    root = HERE.parent
    out = subprocess.run(["git", "grep", "-l", "operator-actions.jsonl"], cwd=root, capture_output=True, text=True).stdout
    readers = {f for f in out.split() if not f.rsplit("/", 1)[-1].startswith("test_") and not f.startswith("docs/")}
    assert readers == {"scripts/away.py"}, readers


def test_a_journal_summary_the_scanner_flags_is_not_served(data):
    _call(data, "vc_1", T0, ended=T0 + 30, summary="the key is sk-live-ABC")
    scan = lambda b: "secret" if b"sk-live" in b else None
    out = A.build(data, [], [], scan=scan)
    assert out["anchor"]["outcome"]["state"] == "done" and out["anchor"]["outcome"]["summary"] is None


def test_a_bare_device_id_stamp_names_no_device(data):
    """_answer_device stamps a device that has no label as its bare id. The card names no device for it."""
    _ledger(data, T0, device="d_7", surface=None)
    a = A.pick_anchor(data)
    assert a["device"] is None and a["device_source"] == "none"


def test_an_answered_card_whose_agent_still_waits_is_working_not_waiting_on_you(data):
    _answer(data, "apr_1", T0, agent="gm")
    a = A.pick_anchor(data)
    assert A.outcome(a, [{"id": "gm", "state": "waiting"}], [])["state"] == "working"
    newer = [{"id": "apr_2", "from_agent": "gm", "question": "next?", "created_at": _iso(T0 + 5)}]
    assert A.outcome(a, [{"id": "gm", "state": "waiting"}], newer)["state"] == "waiting_on_you"
    assert A.outcome(a, [{"id": "gm", "state": "idle", "last_used_ts": T0 + 9}], [])["state"] == "done"


@pytest.mark.parametrize("raw,want", [("ios", "phone"), ("phone", "phone"), ("watch", "watch"), ("web", "web"),
                                      ("voice", "voice"), ("gateway", "unknown"), ("Quest-channel", "unknown"),
                                      (None, "unknown")])
def test_anchor_surface_is_always_one_of_the_rfc_values(raw, want):
    assert A.norm_surface(raw) == want


def test_a_screen_anchor_from_surface_reports_phone_not_ios(data):
    (data / "state" / "arturo").mkdir()
    (data / "state" / "arturo" / "active-surface.json").write_text(json.dumps({"devices": {
        "ios": {"route": "/agents", "updated_at": T0}}}))
    assert A.build(data, [], [], mode="screen", scan=no_secrets)["anchor"]["surface"] == "phone"


def test_an_older_operator_answer_is_found_past_many_newer_agent_gates(data):
    _answer(data, "apr_me", T0)
    for i in range(60):
        _answer(data, f"apr_gate_{i}", T0 + 10 + i, by="dev-seat")
    assert A.pick_anchor(data)["ref"] == "apr_me"


def test_an_unregistered_crashed_row_is_never_down(data):
    assert A.down_now(data, [{"id": "x", "state": "crashed", "unregistered": True}]) == []


def test_with_no_action_yet_the_card_lists_everything_since_install(data):
    cards = [{"id": "apr_a", "from_agent": "dev", "question": "first question", "created_at": _iso(T0)}]
    out = A.build(data, [], cards, scan=no_secrets)
    assert out["anchor"] is None and out["reason"] == "no_action_yet"
    assert out["moved_count"] == 1 and out["moved"][0]["kind"] == "card"


def test_last_person_message_is_the_newest_person_send_per_agent(tmp_path):
    data = tmp_path
    (data / "state").mkdir()
    A.record_message(data, "gm", "old", scan=no_secrets, now=T0, person=True)
    A.record_message(data, "gm", "newer", scan=no_secrets, now=T0 + 60, person=True)
    A.record_message(data, "gm", "automation later", scan=no_secrets, now=T0 + 120, person=False)
    A.record_message(data, "dev", "a device, before the person mark", device="d_1:iPhone", scan=no_secrets, now=T0 + 5)
    A.record_message(data, "bot", "no device, no surface, no mark", scan=no_secrets, now=T0 + 9)
    got = A.last_person_message_at(data)
    assert got == {"gm": A.iso(T0 + 60), "dev": A.iso(T0 + 5)}


def test_last_person_message_finds_an_old_one_and_the_rotated_file(tmp_path):
    (tmp_path / "state").mkdir()
    A.record_message(tmp_path, "old-agent", "long ago", scan=no_secrets, now=T0, person=True)
    led = tmp_path / "state" / "operator-actions.jsonl"
    os.replace(led, str(led) + ".1")                                 # rotated away
    for i in range(500):
        A.record_message(tmp_path, f"a{i % 7}", "x" * 200, scan=no_secrets, now=T0 + 10 + i, person=True)
    got = A.last_person_message_at(tmp_path)
    assert got["old-agent"] == A.iso(T0) and got["a0"] == A.iso(T0 + 10 + 497)
    A.record_message(tmp_path, "old-agent", "again", scan=no_secrets, now=T0 + 9999, person=True)
    assert A.last_person_message_at(tmp_path)["old-agent"] == A.iso(T0 + 9999)     # the cache follows a send
    assert A.last_person_message_at(tmp_path / "nowhere") == {}


# ---- one agent's card (GET /away?agent=<id>) ---------------------------------------------------------

def _card(d, rid, agent, at):
    return {"id": rid, "from_agent": agent, "question": f"{agent} needs you", "created_at": _iso(at)}


def _task(d, tid, agent, at):
    con = sqlite3.connect(d / "state" / "tasks.db")
    con.execute("INSERT INTO tasks VALUES (?,?,?,?,?)", (tid, f"task {tid}", "done", agent, _iso(at)))
    con.commit(); con.close()


def test_one_agent_card_anchors_on_your_last_action_toward_that_agent(data):
    _ledger(data, T0, target="alpha", said="alpha, fix it")
    _answer(data, "apr_beta", T0 + 100, agent="beta")          # newer, but toward another agent
    _ledger(data, T0 + 200, target="beta", said="beta, ship it")
    fleet = A.build(data, [], [], scan=no_secrets)
    one = A.build(data, [], [], scan=no_secrets, agent="alpha")
    assert fleet["anchor"]["target"] == "beta"
    assert one["anchor"]["target"] == "alpha" and one["anchor"]["said"] == "alpha, fix it"
    assert one["anchor"]["id"] != A.build(data, [], [], scan=no_secrets, agent="beta")["anchor"]["id"]


def test_one_agent_card_answer_anchor_is_found_past_twenty_newer_answers_to_others(data):
    _answer(data, "apr_alpha", T0, agent="alpha")
    for i in range(25):
        _answer(data, f"apr_o{i}", T0 + 10 + i, agent="other")
    one = A.build(data, [], [], scan=no_secrets, agent="alpha")
    assert one["anchor"]["kind"] == "answer" and one["anchor"]["target"] == "alpha"


def test_one_agent_card_message_anchor_is_found_past_the_fleet_ledger_window(data):
    _ledger(data, T0, target="alpha", said="alpha, fix it")
    for i in range(300):                                        # more than the fleet's 200-line tail
        _ledger(data, T0 + 10 + i, target="other", said=f"other {i}")
    assert A.build(data, [], [], scan=no_secrets, agent="alpha")["anchor"]["said"] == "alpha, fix it"


def test_one_agent_card_lists_only_its_items_up_to_twenty_with_the_full_count(data):
    _ledger(data, T0, target="alpha")
    for i in range(60):                                         # the fleet's LIMIT 50 would cut alpha's out
        _task(data, f"o{i}", "other", T0 + 1000 + i)
    for i in range(25):
        _task(data, f"a{i}", "alpha", T0 + 10 + i)
    cards = [_card(data, "apr_a1", "alpha", T0 + 5), _card(data, "apr_o1", "other", T0 + 6)]
    one = A.build(data, [], cards, scan=no_secrets, agent="alpha")
    assert one["moved_count"] == 26 and len(one["moved"]) == 20
    assert {m["agent"] for m in one["moved"]} == {"alpha"}
    fleet = A.build(data, [], cards, scan=no_secrets)
    assert len(fleet["moved"]) == A.MOVED_MAX                  # the fleet card is unchanged


def test_one_agent_card_down_now_is_that_agent_alone(data):
    _ledger(data, T0, target="alpha")
    agents = [{"id": "alpha", "state": "crashed"}, {"id": "beta", "state": "crashed"}]
    assert [d["agent"] for d in A.build(data, agents, [], scan=no_secrets, agent="alpha")["down_now"]] == ["alpha"]
    assert len(A.build(data, agents, [], scan=no_secrets)["down_now"]) == 2


def test_no_action_toward_this_agent_is_a_null_anchor_with_its_items(data):
    _ledger(data, T0, target="beta")
    _task(data, "a1", "alpha", T0 + 5)
    one = A.build(data, [], [], scan=no_secrets, agent="alpha")
    assert one["anchor"] is None and one["reason"] == "no_action_yet"
    assert [m["agent"] for m in one["moved"]] == ["alpha"]


def test_a_voice_call_anchors_only_the_voice_assistants_card(data):
    _call(data, "c1", T0, ended=T0 + 30)
    assert A.build(data, [], [], scan=no_secrets, agent="arturo")["anchor"]["kind"] == "call"
    assert A.build(data, [], [], scan=no_secrets, agent="alpha")["anchor"] is None


def test_the_same_action_anchoring_the_fleet_and_one_agent_keeps_two_summary_caches(data):
    """One action can anchor both cards with different moved lists; one cache key would rewrite each time."""
    _ledger(data, T0, target="alpha")
    _task(data, "o1", "other", T0 + 5)
    fleet = A.build(data, [], [], scan=no_secrets)
    one = A.build(data, [], [], scan=no_secrets, agent="alpha")
    assert fleet["anchor"]["at"] == one["anchor"]["at"]           # the same action
    assert fleet["anchor"]["id"] != one["anchor"]["id"]
    assert fleet["summary"]["text"] != one["summary"]["text"]     # each card's own moved list


# ---- r1: a rotated seat's names, the message and rotation filters, the fleet cache key ---------------

def test_a_rotated_seat_is_found_under_its_session_names(data):
    """The ledger records the tmux session (gm-g5), a green may file cards as gm-g5; the dashboard asks ?agent=gm."""
    _ledger(data, T0, target="gm-g5", said="gm, fix it")
    _ledger(data, T0 + 1, target="gmx", said="not gm")             # a different seat whose name starts with gm
    _task(data, "t1", "gm-gen6", T0 + 10)
    # gm-gx first: a matcher loose enough to take it would link /approvals/apr_x (r3 LOW)
    cards = [_card(data, "apr_x", "gm-gx", T0 + 21), _card(data, "apr_g", "gm-g5", T0 + 20)]
    agents = [{"id": "gm", "state": "working"}]
    one = A.build(data, agents, cards, scan=no_secrets, agent="gm")
    assert (one["anchor"]["kind"], one["anchor"]["said"], one["anchor"]["target"]) == ("message", "gm, fix it", "gm")
    # a card the green filed as gm-g5 after your message: waiting on you, linked to that card (r2 BLOCKER)
    assert one["anchor"]["outcome"]["state"] == "waiting_on_you"
    assert one["anchor"]["outcome"]["link"] == "/approvals/apr_g"
    # the seat, never a generation's name
    assert sorted(m["text"][:8] for m in one["moved"]) == sorted(["Done: ta", "gm asks:"])
    assert A.build(data, agents, cards, scan=no_secrets, agent="gm-g5")["anchor"]["id"] == one["anchor"]["id"]


def test_an_answer_on_a_card_a_green_filed_anchors_the_seat(data):
    _answer(data, "apr_g", T0, agent="gm-g7", answer="yes, gm")
    _answer(data, "apr_o", T0 + 5, agent="gmail-bot", answer="yes, mail")   # newer, another seat: never gm's anchor
    assert A.build(data, [], [], scan=no_secrets, agent="gm")["anchor"]["kind"] == "answer"
    assert A.build(data, [], [], scan=no_secrets, agent="gm")["anchor"]["said"] == "yes, gm"


def test_one_agent_card_messages_and_rotations_are_its_own(data):
    _ledger(data, T0, target="alpha")
    con = sqlite3.connect(data / "state" / "tasks.db")
    for i, who in enumerate(["alpha", "beta"] * 30):                # 60 rows: beta's would fill a fleet LIMIT 50
        con.execute("INSERT INTO messages VALUES (?,?,?,?,?)", (f"m{i}", who, "operator", f"from {who}", _iso(T0 + 10 + i)))
    con.commit(); con.close()
    reg = sqlite3.connect(data / "state" / "orchestra-registry.db")
    reg.execute("CREATE TABLE generations (root TEXT, generation INTEGER, promoted_at TEXT)")
    reg.executemany("INSERT INTO generations VALUES (?,?,?)", [("alpha", 2, _iso(T0 + 5)), ("beta", 9, _iso(T0 + 6))])
    reg.commit(); reg.close()
    one = A.build(data, [], [], scan=no_secrets, agent="alpha")
    assert {m["agent"] for m in one["moved"]} == {"alpha"}
    # 30 of alpha's messages (a rotation is never an item); beta's 30 messages leaking in would change it
    assert one["moved_count"] == 30


def test_one_agents_last_message_survives_a_ledger_rotation(data):
    led = data / "state" / "operator-actions.jsonl"
    _ledger(data, T0, target="alpha", said="before the rotation")
    os.replace(led, str(led) + ".1")
    _ledger(data, T0 + 10, target="beta")
    assert A.build(data, [], [], scan=no_secrets, agent="alpha")["anchor"]["said"] == "before the rotation"


def test_the_fleet_anchor_id_is_unchanged():
    """The fleet summary cache key must not move (every cached summary would miss once)."""
    import hashlib
    a = {"kind": "message", "ref": "gm@2026-01-01T00:00:00Z"}
    assert A.anchor_id(a) == "a_" + hashlib.sha256(b"message|gm@2026-01-01T00:00:00Z").hexdigest()[:12]


# ---- avatar-dev 12-02 (msg_4d099c6f): the answer names the agent it is for ------------------------------------

def test_every_one_agent_answer_names_its_agent_and_the_fleet_answer_never_does(data):
    """The client draws a strip only when the answer names its chat's agent: an API that ignores ?agent= answers the
    fleet card, which may be anchored on that very agent, and must not read as its card."""
    no_action = A.build(data, [], [], scan=no_secrets, agent="gm-g5")
    assert (no_action["anchor"], no_action["reason"], no_action["agent"]) == (None, "no_action_yet", "gm")
    no_presence = A.build(data, [], [], mode="screen", scan=no_secrets, agent="gm")
    assert (no_presence["reason"], no_presence["agent"]) == ("no_presence_yet", "gm")
    _ledger(data, T0, target="gm-g5", said="gm, fix it")
    one = A.build(data, [], [], scan=no_secrets, agent="gm")
    assert (one["anchor"]["target"], one["agent"]) == ("gm", "gm")
    fleet = A.build(data, [], [], scan=no_secrets)
    assert fleet["anchor"]["target"] == "gm" and "agent" not in fleet       # the seat on the fleet card too


# ---- Shaw 12-02 (gm msg_6270fa09): the card appears only after a while without input from you -------------

@pytest.fixture
def no_config(tmp_path, monkeypatch):
    """No [away] section anywhere: neither ORCHESTRA_CONFIG nor <ORCHESTRA_ROOT>/orchestra.toml."""
    monkeypatch.delenv("ORCHESTRA_CONFIG", raising=False)
    monkeypatch.setenv("ORCHESTRA_ROOT", str(tmp_path / "no-root"))


def _config(tmp_path, monkeypatch, body, *, via_root=False):
    cfg = tmp_path / "orchestra.toml"
    cfg.write_text(body)
    os.utime(cfg, ns=(time.time_ns(), time.time_ns() + len(body) + 7))   # a new mtime each write: re-read
    if via_root:
        monkeypatch.delenv("ORCHESTRA_CONFIG", raising=False)
        monkeypatch.setenv("ORCHESTRA_ROOT", str(tmp_path))
    else:
        monkeypatch.setenv("ORCHESTRA_CONFIG", str(cfg))


def _row(d, row, name="operator-actions.jsonl"):
    with open(d / "state" / name, "a") as f:
        f.write(json.dumps(row) + "\n")


NOW = T0 + 100_000


def test_input_five_minutes_ago_does_not_show_the_card_and_sends_no_items(data, no_config):
    _ledger(data, NOW - 2000, target="gm", said="gm, fix it")
    _task(data, "t1", "gm", NOW - 1000)
    _ledger(data, NOW - 300, target="pm-x", said="hi")             # your last input anywhere: another agent
    one = A.build(data, [], [], scan=no_secrets, agent="gm", now=NOW)
    assert (one["away_for_s"], one["show"]) == (300, False)
    assert one["moved"] == [] and one["summary"] is None and one["down_now"] == []
    assert one["moved_count"] == 1 and one["anchor"]["target"] == "gm"
    fleet = A.build(data, [], [], scan=no_secrets, now=NOW)
    assert (fleet["away_for_s"], fleet["show"]) == (300, False)


def test_thirty_one_minutes_without_input_shows_the_card(data, no_config):
    _ledger(data, NOW - 1860, target="gm", said="gm, fix it")
    _task(data, "t1", "gm", NOW - 1000)
    one = A.build(data, [], [], scan=no_secrets, agent="gm", now=NOW)
    assert (one["away_for_s"], one["show"]) == (1860, True)
    assert [m["text"] for m in one["moved"]] == ["Done: task t1 (gm)"] and one["summary"]["text"]


def test_the_threshold_comes_from_orchestra_toml_and_a_bad_value_keeps_thirty_minutes(data, tmp_path, monkeypatch):
    _ledger(data, NOW - 300, target="gm")
    _config(tmp_path, monkeypatch, "[away]\nmin_away_s = 60\n")
    assert A.build(data, [], [], scan=no_secrets, now=NOW)["show"] is True
    # no ORCHESTRA_CONFIG: <ORCHESTRA_ROOT>/orchestra.toml, as the other readers of [push] etc. (r1 SHOULD-FIX 5)
    _config(tmp_path, monkeypatch, "[away]\nmin_away_s = 120\n", via_root=True)
    assert A.min_away_s() == 120
    for bad in ("[away]\nmin_away_s = -5\n", "[away]\nmin_away_s = \"soon\"\n", "[away]\nmin_away_s = true\n",
                "[away]\nmin_away_s = 60.0\n", "[away\n", ""):
        _config(tmp_path, monkeypatch, bad)
        assert A.min_away_s() == 1800, bad
        assert A.build(data, [], [], scan=no_secrets, now=NOW)["show"] is False


def test_only_your_own_input_counts(data, no_config):
    """An automated send, an agent answering its own menu, or a bare fleet-bearer menu answer (which an agent can
    make: r1 BLOCKER) is not you."""
    _ledger(data, NOW - 4000, target="gm", said="gm, fix it")
    _row(data, {"kind": "message", "at": _iso(NOW - 60), "target": "gm", "said": "x", "person": False})
    _row(data, {"kind": "message", "at": _iso(NOW - 55), "target": "gm", "said": "x"})        # no mark: not you
    _row(data, {"session": "gm", "at": _iso(NOW - 50), "by": "gm", "surface": None}, "menu-answers.jsonl")
    _row(data, {"session": "gm", "at": _iso(NOW - 45), "by": None, "device": None, "surface": None},
         "menu-answers.jsonl")
    assert A.build(data, [], [], scan=no_secrets, now=NOW)["away_for_s"] == 4000
    # your answer to a live menu from the web, or from a paired device, is you
    # a web row that names nobody is not evidence it was you (grok first pass on 05965452)
    _row(data, {"session": "gm", "at": _iso(NOW - 40), "by": None, "surface": "web"}, "menu-answers.jsonl")
    _row(data, {"session": "gm", "at": _iso(NOW - 35), "by": "  ", "surface": "web"}, "menu-answers.jsonl")
    assert A.build(data, [], [], scan=no_secrets, now=NOW)["away_for_s"] == 4000
    _row(data, {"session": "gm", "at": _iso(NOW - 30), "by": "shaw", "surface": "web"}, "menu-answers.jsonl")
    assert A.build(data, [], [], scan=no_secrets, now=NOW)["away_for_s"] == 30
    _row(data, {"session": "gm", "at": _iso(NOW - 20), "by": None, "device": "dev_7:iPhone"}, "menu-answers.jsonl")
    assert A.build(data, [], [], scan=no_secrets, now=NOW)["away_for_s"] == 20
    _answer(data, "apr_a", NOW - 10, agent="gm")
    assert A.build(data, [], [], scan=no_secrets, now=NOW)["away_for_s"] == 10


def test_your_send_is_found_behind_many_automated_rows_and_a_ledger_rotation(data, no_config):
    """r1 SHOULD-FIX 2: 200+ automated rows after your send, and a rotation right after it."""
    _ledger(data, NOW - 100, target="gm", said="gm, fix it")
    for i in range(300):
        _row(data, {"kind": "message", "at": _iso(NOW - 99 + i * 0.1), "target": "gm", "said": "continue",
                    "person": False})
    assert A.build(data, [], [], scan=no_secrets, now=NOW)["away_for_s"] == 100
    os.replace(data / "state" / "operator-actions.jsonl", data / "state" / "operator-actions.jsonl.1")
    _row(data, {"kind": "message", "at": _iso(NOW - 5), "target": "gm", "said": "continue", "person": False})
    assert A.build(data, [], [], scan=no_secrets, now=NOW)["away_for_s"] == 100


def test_an_open_terminal_or_a_live_call_is_you_right_now(data, no_config):
    """r1 SHOULD-FIX 3 + 4: typing in a live terminal or talking on a call is input until it ends."""
    _ledger(data, NOW - 5000, target="gm")
    term = {"kind": "terminal", "target": "gm", "device": "dev_7:iPhone", "surface": "phone", "person": True}
    _row(data, dict(term, event="open", at=_iso(NOW - 2400)))
    assert A.build(data, [], [], scan=no_secrets, now=NOW)["away_for_s"] == 0       # 40 min in a terminal: you
    _row(data, dict(term, event="close", at=_iso(NOW - 600)))
    assert A.build(data, [], [], scan=no_secrets, now=NOW)["away_for_s"] == 600
    _row(data, dict(term, event="open", at=_iso(NOW - 13 * 3600), target="pm-x"))   # a dropped socket, long ago
    assert A.build(data, [], [], scan=no_secrets, now=NOW)["away_for_s"] == 600
    _row(data, dict(term, event="open", at=_iso(NOW - 100), person=False, target="ops"))   # automation's terminal
    assert A.build(data, [], [], scan=no_secrets, now=NOW)["away_for_s"] == 600
    _call(data, "c1", NOW - 2100, status="live")                                    # 35 min into a call
    assert A.build(data, [], [], scan=no_secrets, now=NOW)["away_for_s"] == 0


def test_a_call_journal_stuck_live_ages_out(data, no_config):
    """grok first pass on 05965452: a journal left at status live (the call ended, the journal was never closed)
    must not hold the card back for ever."""
    _ledger(data, NOW - 30000, target="gm")
    _call(data, "c-stuck", NOW - A.CALL_LIVE_MAX_S - 60, status="live")
    assert A.build(data, [], [], scan=no_secrets, now=NOW)["away_for_s"] == A.CALL_LIVE_MAX_S + 60
    _call(data, "c-now", NOW - 600, status="live")                                  # a real call in progress
    assert A.build(data, [], [], scan=no_secrets, now=NOW)["away_for_s"] == 0


def test_with_show_false_a_down_agent_is_held_back_too(data, no_config):
    """grok first pass on 05965452: the clear of down_now is exercised with a seat that IS down."""
    agents = [{"id": "seat", "state": "crashed"}]
    _ledger(data, NOW - 300, target="seat")
    held = A.build(data, agents, [], scan=no_secrets, now=NOW)
    assert held["show"] is False and held["down_now"] == []
    shown = A.build(data, agents, [], scan=no_secrets, now=NOW + 1800)
    assert shown["show"] is True and [d["agent"] for d in shown["down_now"]] == ["seat"]


def test_no_input_ever_shows_the_welcome_card(data, no_config):
    out = A.build(data, [], [], scan=no_secrets)
    assert (out["away_for_s"], out["show"]) == (None, True)


# ---- Shaw rule 2 (12-02, gm msg_c42ae0dc): the card says what happened since you last LOOKED ---------------

def test_since_counts_from_your_last_look_not_your_last_message(data, no_config):
    """His last message was hours ago; he last looked an hour ago. Only what moved after the look is news, and the
    anchor (what you last said) is unchanged."""
    _ledger(data, NOW - 20000, target="gm", said="gm, fix it")
    _task(data, "old", "gm", NOW - 10000)                       # before the look: he saw it
    _task(data, "new", "gm", NOW - 1000)                        # after the look: news
    full = A.build(data, [], [], scan=no_secrets, agent="gm", now=NOW)
    assert full["moved_count"] == 2 and full["since"] is None
    looked = A.build(data, [], [], scan=no_secrets, agent="gm", now=NOW, since=NOW - 3600)
    assert [m["text"] for m in looked["moved"]] == ["Done: task new (gm)"]
    assert looked["anchor"]["said"] == "gm, fix it" and looked["since"] == A.iso(NOW - 3600)
    assert looked["summary"]["text"] == "Done: task new (gm)."                # its own window, never the anchor's cache
    future = A.build(data, [], [], scan=no_secrets, agent="gm", now=NOW, since=NOW + 60)
    assert future["moved_count"] == 2 and future["since"] is None              # a since ahead of now: the anchor


def test_cards_filed_for_you_and_cards_you_answered_since_are_listed(data, monkeypatch):
    monkeypatch.setattr(A, "min_away_s", lambda: 0)                   # the window, not the threshold, is under test
    _ledger(data, NOW - 20000, target="gm")
    _answer(data, "apr_before", NOW - 9000, agent="gm")               # answered before the look
    _answer(data, "apr_after", NOW - 500, agent="gm")                 # answered after it
    _answer(data, "apr_other", NOW - 400, agent="pm-x")               # another agent's
    _answer(data, "apr_self", NOW - 300, agent="gm", by="gm")         # the agent's own gate: not you
    pending = [_card(data, "apr_wait", "gm", NOW - 200), _card(data, "apr_old", "gm", NOW - 9000),
               dict(_card(data, "apr_rot", "gm", NOW - 100), question="gm moved to generation 156")]
    one = A.build(data, [], pending, scan=no_secrets, agent="gm", now=NOW, since=NOW - 3600)
    assert [(c["id"], c["state"]) for c in one["cards"]] == [("apr_wait", "waiting"), ("apr_after", "answered")]
    fleet = A.build(data, [], pending, scan=no_secrets, now=NOW, since=NOW - 3600)
    assert [c["id"] for c in fleet["cards"]] == ["apr_wait", "apr_other", "apr_after"]
    monkeypatch.setattr(A, "min_away_s", lambda: 1800)                # input 400 s ago: held back, cards too
    held = A.build(data, [], pending, scan=no_secrets, agent="gm", now=NOW, since=NOW - 3600)
    assert held["show"] is False and held["cards"] == []


# ---- rule 2: one builder for the web and the apps -- replies, links, in_short (ios-watch-dev msg_e8c2a0b3) --------

REPLIES3 = [{"ts": "2026-12-02T21:10:00Z", "text": "**#802 is live.** The strip no longer lists rotations."},
            {"ts": "2026-12-02T21:20:00Z", "text": "Merged #806. Proof: [PR 806](https://github.com/o/r/pull/806)."},
            {"ts": "2026-12-02T21:40:00Z", "text": "Card filed; see https://example.test/away?x=1."}]


def test_three_replies_and_a_card_after_since_are_listed_and_never_nothing_moved(data, monkeypatch):
    """gm's red test: 3 gm replies + 1 card after `since` -> 3 replies listed, not "Nothing moved"."""
    monkeypatch.setattr(A, "min_away_s", lambda: 0)
    _ledger(data, NOW - 20000, target="gm", said="gm, fix it")
    asked = []
    fn = lambda agent, start: asked.append((agent, start)) or {"ok": True, "replies": REPLIES3, "count": 3,
                                                                 "partial": False}
    out = A.build(data, [], [_card(data, "apr_1", "gm", NOW - 100)], scan=no_secrets, agent="gm-g7", now=NOW,
                  since=NOW - 3600, replies_fn=fn)
    # the seat, from the look; then from your action, for the anchor's outcome (the look came after it)
    assert asked == [("gm", NOW - 3600), ("gm", NOW - 20000)]
    assert [r["one_line"] for r in out["replies"]] == [
        "Card filed; see https://example.test/away?x=1.", "Merged #806. Proof: PR 806.",
        "#802 is live. The strip no longer lists rotations."]
    assert out["deliverables"] == [{"title": "example.test/away?x=1", "url": "https://example.test/away?x=1"},
                                   {"title": "PR 806", "url": "https://github.com/o/r/pull/806"}]
    assert out["in_short"] == "Since you last looked: 3 answers, 1 card waiting on you and 2 links."
    assert out["summary"]["text"] == "gm asks: gm needs you."      # the rules sentence names what moved: kept
    assert "Nothing moved" not in json.dumps(out)
    # with no card in the window, the rules sentence would say "Nothing moved": in_short replaces it
    alone = A.build(data, [], [], scan=no_secrets, agent="gm", now=NOW, since=NOW - 3600, replies_fn=fn)
    assert alone["summary"]["text"] == alone["in_short"] == "Since you last looked: 3 answers and 2 links."


def test_without_since_replies_count_from_your_last_message_and_the_fleet_card_reads_no_chat(data, monkeypatch):
    monkeypatch.setattr(A, "min_away_s", lambda: 0)
    _ledger(data, NOW - 20000, target="gm")
    asked = []
    fn = lambda agent, start: asked.append(start) or {"ok": True, "replies": [], "count": 0, "partial": False}
    quiet = A.build(data, [], [], scan=no_secrets, agent="gm", now=NOW, replies_fn=fn)
    assert asked == [NOW - 20000]
    assert quiet["in_short"] == "Nothing moved since then." and quiet["summary"]["text"] == "Nothing moved since then."
    fleet = A.build(data, [], [], scan=no_secrets, now=NOW, replies_fn=fn)
    assert asked == [NOW - 20000] and fleet["replies"] == []


def test_replies_it_could_not_read_never_read_as_nothing_moved(data, monkeypatch):
    monkeypatch.setattr(A, "min_away_s", lambda: 0)
    _ledger(data, NOW - 20000, target="gm")
    for broken in (lambda a, s: None, lambda a, s: 1 / 0, lambda a, s: {"ok": True, "replies": "x"}):
        out = A.build(data, [], [], scan=no_secrets, agent="gm", now=NOW, replies_fn=broken)
        assert out["replies"] == [] and out["in_short"] == "Couldn't read this chat's replies just now."
        assert out["replies_partial"] is True
        assert out["summary"]["text"] == out["in_short"]


def test_held_back_reads_no_chat_and_carries_no_replies(data, no_config):
    _ledger(data, NOW - 60, target="gm")
    calls = []
    out = A.build(data, [], [], scan=no_secrets, agent="gm", now=NOW,
                  replies_fn=lambda a, s: calls.append(a) or {"ok": True, "replies": REPLIES3, "count": 3})
    assert out["show"] is False and calls == []
    assert (out["replies"], out["deliverables"], out["in_short"], out["replies_count"]) == ([], [], None, 0)


def test_replies_cap_at_twenty_newest_and_the_count_keeps_the_total(data, monkeypatch):
    monkeypatch.setattr(A, "min_away_s", lambda: 0)
    _ledger(data, NOW - 20000, target="gm")
    many = [{"ts": f"2026-12-02T21:{10 + i:02d}:00Z", "text": f"reply {i}"} for i in range(25)]
    out = A.build(data, [], [], scan=no_secrets, agent="gm", now=NOW,
                  replies_fn=lambda a, s: {"ok": True, "replies": many, "count": 60, "partial": True})
    assert len(out["replies"]) == 20 and out["replies"][0]["one_line"] == "reply 24"
    assert (out["replies_count"], out["replies_partial"]) == (60, True)


def test_one_line_keeps_issue_numbers_and_snake_case():
    assert A.one_line("## Done: #803 adds away_for_s") == "Done: #803 adds away_for_s"
    assert A.one_line("> - **Live:** `show` is true") == "Live: show is true"
    assert A.one_line("```\ncode\n```") == "code"
    assert len(A.one_line("x" * 200)) == 140


# ---- grok delta on 00e90552 + gm trims (12-02) ---------------------------------------------------------------

def test_the_headline_counts_answers_and_the_rows_stay_complete(data, monkeypatch):
    monkeypatch.setattr(A, "min_away_s", lambda: 0)
    _ledger(data, NOW - 20000, target="gm")
    nine = [{"ts": f"2026-12-02T21:{10 + i:02d}:00Z", "text": f"line {i}"} for i in range(9)]
    out = A.build(data, [], [], scan=no_secrets, agent="gm", now=NOW,
                  replies_fn=lambda a, s: {"ok": True, "replies": nine, "count": 9, "answers": 3, "partial": False})
    assert len(out["replies"]) == 9 and (out["replies_count"], out["replies_answers"]) == (9, 3)
    assert out["in_short"] == "Since you last looked: 3 answers."


def test_a_since_window_or_a_held_card_writes_no_summary_file(data, monkeypatch):
    summaries = data / "state" / "away-summary"
    _ledger(data, NOW - 20000, target="gm")
    _task(data, "t1", "gm", NOW - 100)
    monkeypatch.setattr(A, "min_away_s", lambda: 0)
    brain = []
    for i in range(5):                                             # five looks, five different since values
        A.build(data, [], [], scan=no_secrets, agent="gm", now=NOW, since=NOW - 3600 - i, write_brain=lambda *a: brain.append(a))
    assert not summaries.exists() or list(summaries.iterdir()) == []
    assert brain == []
    monkeypatch.setattr(A, "min_away_s", lambda: 10 ** 9)          # held back
    A.build(data, [], [], scan=no_secrets, agent="gm", now=NOW, write_brain=lambda *a: brain.append(a))
    assert not summaries.exists() or list(summaries.iterdir()) == []
    assert brain == []
    monkeypatch.setattr(A, "min_away_s", lambda: 0)                # shown, no since: the anchor's cache, as before
    A.build(data, [], [], scan=no_secrets, agent="gm", now=NOW, write_brain=lambda *a: brain.append(a))
    assert len(list(summaries.iterdir())) == 1 and len(brain) == 1


def test_a_dismissed_card_is_not_listed_as_answered_and_both_time_formats_count(data, monkeypatch):
    monkeypatch.setattr(A, "min_away_s", lambda: 0)
    _ledger(data, NOW - 20000, target="gm")
    con = sqlite3.connect(data / "state" / "tasks.db")
    row = "INSERT INTO approval_requests VALUES (?,?,?,?,?,?,?,?,?,?)"
    plus = lambda t: _dt.datetime.fromtimestamp(t, _dt.timezone.utc).isoformat()          # "+00:00", fractions
    con.execute(row, ("apr_dis", "gm", "drop it?", None, "discarded", plus(NOW - 900), plus(NOW - 500), "web", "operator", None))
    con.execute(row, ("apr_plus", "gm", "ok?", "yes", "answered", plus(NOW - 900), plus(NOW - 3600 + 0.4), "web", "operator", None))
    con.execute(row, ("apr_edge", "gm", "edge?", "yes", "answered", plus(NOW - 900), plus(NOW - 3600 - 0.4), "web", "operator", None))
    con.commit(); con.close()
    out = A.build(data, [], [], scan=no_secrets, agent="gm", now=NOW, since=NOW - 3600)
    assert [c["id"] for c in out["cards"]] == ["apr_plus"]            # 0.4 s after the look counts; 0.4 s before not


def test_cards_past_the_moved_cap_are_not_counted_again_as_other_updates(data, monkeypatch):
    monkeypatch.setattr(A, "min_away_s", lambda: 0)
    _ledger(data, NOW - 20000, target="gm")
    pending = [_card(data, f"apr_{i}", "gm", NOW - 100 - i) for i in range(30)]
    out = A.build(data, [], pending, scan=no_secrets, agent="gm", now=NOW,
                  replies_fn=lambda a, s: {"ok": True, "replies": [], "count": 0, "partial": False})
    assert out["moved_count"] == 30 and len(out["moved"]) == A.MOVED_MAX_AGENT
    assert "other update" not in out["in_short"]


def test_every_answer_carries_the_threshold_shown_or_held(data, tmp_path, monkeypatch):
    _ledger(data, NOW - 300, target="gm")
    _config(tmp_path, monkeypatch, "[away]\nmin_away_s = 600\n")
    held = A.build(data, [], [], scan=no_secrets, agent="gm", now=NOW)
    shown = A.build(data, [], [], scan=no_secrets, agent="gm", now=NOW + 400)
    assert (held["show"], held["min_away_s"]) == (False, 600) and (shown["show"], shown["min_away_s"]) == (True, 600)
    assert A.build(data, [], [], scan=no_secrets, now=NOW)["min_away_s"] == 600          # the fleet form too


# ---- grok delta on b63d8f42 (12-02) ----------------------------------------------------------------------

def test_cards_past_the_list_cap_still_count_in_the_short_line(data, monkeypatch):
    monkeypatch.setattr(A, "min_away_s", lambda: 0)
    _ledger(data, NOW - 20000, target="gm")
    pending = [_card(data, f"apr_{i}", "gm", NOW - 100 - i) for i in range(A.CARDS_MAX + 5)]
    out = A.build(data, [], pending, scan=no_secrets, agent="gm", now=NOW, since=NOW - 3600,
                  replies_fn=lambda a, s: {"ok": True, "replies": [], "count": 0, "partial": False})
    assert len(out["cards"]) == A.CARDS_MAX
    assert out["in_short"] == f"Since you last looked: {A.CARDS_MAX + 5} cards waiting on you."
    assert not any(k.startswith("_") for k in out)


def test_a_partial_read_that_found_nothing_never_says_nothing_moved(data, monkeypatch):
    monkeypatch.setattr(A, "min_away_s", lambda: 0)
    _ledger(data, NOW - 20000, target="gm")
    out = A.build(data, [], [], scan=no_secrets, agent="gm", now=NOW,
                  replies_fn=lambda a, s: {"ok": True, "replies": [], "count": 0, "partial": True})
    assert out["in_short"] == "Couldn't read all of this chat's replies just now."
    assert out["summary"]["text"] == out["in_short"] and out["replies_partial"] is True


def test_a_screen_card_with_no_presence_row_still_lists_the_cards_since_the_look(data, monkeypatch):
    monkeypatch.setattr(A, "min_away_s", lambda: 0)
    out = A.build(data, [], [_card(data, "apr_s", "gm", NOW - 100)], mode="screen", scan=no_secrets, agent="gm",
                  now=NOW, since=NOW - 3600,
                  replies_fn=lambda a, s: {"ok": True, "replies": [], "count": 0, "partial": False})
    assert out["reason"] == "no_presence_yet"
    assert [c["id"] for c in out["cards"]] == ["apr_s"]
    assert out["in_short"] == "Since you last looked: 1 card waiting on you."


# ---- the anchor's outcome comes from what the chat answered (gm msg_178a190d 12-03, Shaw: "a lie") ----------------

ACK = ("Got it: checking prod for the onboarding flow and turning sign-ups on if it is ready.\n\n⤷ continuing")
FINAL = "Yes: onboarding is live on prod. Sign-ups are on and /signup answers 200; I texted you the link."


def _from(replies):
    """A replies_fn over a fixed chat: the replies after `start`, as the API's GET /api/agents/<id>/replies does."""
    def fn(agent, start):
        got = [r for r in replies if A.epoch(r["ts"]) > start]
        return {"ok": True, "replies": got, "count": len(got), "partial": False}
    return fn


def test_an_ack_then_the_final_reply_reads_done_with_the_answer_never_still_working(data, monkeypatch):
    """The 12-03 case: the turn's first reply was the ack, the same turn answered later, and the seat is busy with
    later work when you look. The outcome is the answer, not the pane state."""
    monkeypatch.setattr(A, "min_away_s", lambda: 0)
    _ledger(data, NOW - 7200, target="pm-x", said="Is the onboarding flow fully deployed to prod?")
    chat = [{"ts": _iso(NOW - 7190), "text": ACK}, {"ts": _iso(NOW - 6900), "text": FINAL}]
    out = A.build(data, [{"id": "pm-x", "state": "working"}], [], scan=no_secrets, agent="pm-x", now=NOW,
                  replies_fn=_from(chat))
    o = out["anchor"]["outcome"]
    assert o["state"] == "done" and o["answer"].startswith("Yes: onboarding is live on prod.")
    assert o["answered_at"] == _iso(NOW - 6900)
    assert not out["in_short"].startswith("Nothing moved")


def test_the_answer_from_a_later_generation_after_a_swap_counts(data, monkeypatch):
    """A swap mid-thread: the ack came from the blue, the answer from the green. The replies are the root's stitched
    chat (asked for the seat root), so the green's answer is the outcome. Asked from your action even though you
    looked after it."""
    monkeypatch.setattr(A, "min_away_s", lambda: 0)
    _ledger(data, NOW - 7200, target="pm-x-g6", said="Is the onboarding flow fully deployed to prod?")
    asked = []
    chat = [{"ts": _iso(NOW - 7190), "text": ACK}, {"ts": _iso(NOW - 3000), "text": FINAL}]
    fn = _from(chat)
    out = A.build(data, [{"id": "pm-x", "state": "working"}], [], scan=no_secrets, agent="pm-x-g7", now=NOW,
                  since=NOW - 1000, replies_fn=lambda a, s: asked.append((a, s)) or fn(a, s))
    assert [a for a, _s in asked] == ["pm-x", "pm-x"]                   # the root, never a generation's session
    assert out["anchor"]["outcome"]["state"] == "done"
    assert out["replies"] == [] and out["in_short"] == "Nothing new since you last looked."


def test_ack_only_replies_leave_a_busy_seat_working_and_a_waiting_card_wins(data, monkeypatch):
    monkeypatch.setattr(A, "min_away_s", lambda: 0)
    _ledger(data, NOW - 7200, target="pm-x")
    ack_only = _from([{"ts": _iso(NOW - 7190), "text": ACK}])
    out = A.build(data, [{"id": "pm-x", "state": "working"}], [], scan=no_secrets, agent="pm-x", now=NOW,
                  replies_fn=ack_only)
    assert out["anchor"]["outcome"]["state"] == "working" and "answer" not in out["anchor"]["outcome"]
    unknown = A.build(data, [], [], scan=no_secrets, agent="pm-x", now=NOW, replies_fn=ack_only)
    assert unknown["anchor"]["outcome"]["state"] == "working"         # an ack says it started
    card = _card(data, "apr_w", "pm-x", NOW - 100)
    waiting = A.build(data, [{"id": "pm-x", "state": "working"}], [card], scan=no_secrets, agent="pm-x", now=NOW,
                      replies_fn=_from([{"ts": _iso(NOW - 6900), "text": FINAL}]))
    assert waiting["anchor"]["outcome"]["state"] == "waiting_on_you"


def test_unreadable_replies_leave_the_outcome_as_the_pane_says(data, monkeypatch):
    monkeypatch.setattr(A, "min_away_s", lambda: 0)
    _ledger(data, NOW - 7200, target="pm-x")
    out = A.build(data, [{"id": "pm-x", "state": "working"}], [], scan=no_secrets, agent="pm-x", now=NOW,
                  replies_fn=lambda a, s: None)
    assert out["anchor"]["outcome"]["state"] == "working"


def test_is_ack_reads_only_the_last_line():
    assert A.is_ack(ACK) and A.is_ack("ok\n⤷ continuing\n\n")
    assert not A.is_ack(FINAL) and not A.is_ack("⤷ continuing was the marker; here is the answer.") and not A.is_ack("")


# ---- grok first pass on f4493225 (12-03) --------------------------------------------------------------------------

def test_a_look_before_the_action_never_takes_an_earlier_reply_as_its_answer(data, monkeypatch):
    monkeypatch.setattr(A, "min_away_s", lambda: 0)
    _ledger(data, NOW - 7200, target="pm-x")
    chat = [{"ts": _iso(NOW - 7500), "text": "An answer to something you asked before."}]
    out = A.build(data, [{"id": "pm-x", "state": "working"}], [], scan=no_secrets, agent="pm-x", now=NOW,
                  since=NOW - 8000, replies_fn=_from(chat))
    assert out["anchor"]["outcome"]["state"] == "working" and "answer" not in out["anchor"]["outcome"]


def test_an_empty_window_from_a_look_never_says_nothing_moved_anywhere(data, monkeypatch):
    monkeypatch.setattr(A, "min_away_s", lambda: 0)
    _ledger(data, NOW - 7200, target="pm-x")
    out = A.build(data, [], [], scan=no_secrets, agent="pm-x", now=NOW, since=NOW - 1000, replies_fn=_from([]))
    assert out["in_short"] == out["summary"]["text"] == "Nothing new since you last looked."
    assert "Nothing moved" not in json.dumps(out)


def test_a_failed_or_partial_read_from_a_look_still_says_so(data, monkeypatch):
    monkeypatch.setattr(A, "min_away_s", lambda: 0)
    _ledger(data, NOW - 7200, target="pm-x")
    failed = A.build(data, [], [], scan=no_secrets, agent="pm-x", now=NOW, since=NOW - 1000, replies_fn=lambda a, s: None)
    assert failed["in_short"] == failed["summary"]["text"] == "Couldn't read this chat's replies just now."
    partial = A.build(data, [], [], scan=no_secrets, agent="pm-x", now=NOW, since=NOW - 1000,
                      replies_fn=lambda a, s: {"ok": True, "replies": [], "count": 0, "partial": True})
    assert partial["in_short"] == "Couldn't read all of this chat's replies just now."


def test_a_progress_reply_rides_a_working_outcome_and_ack_only_overrides_a_done_pane(data, monkeypatch):
    monkeypatch.setattr(A, "min_away_s", lambda: 0)
    _ledger(data, NOW - 7200, target="pm-x")
    progress = "Sign-ups are on; now checking /signup on prod.\n\n⤷ continuing"
    done_pane = [{"id": "pm-x", "state": "idle", "last_used_ts": NOW - 100}]          # the pane alone would say done
    out = A.build(data, done_pane, [], scan=no_secrets, agent="pm-x", now=NOW,
                  replies_fn=_from([{"ts": _iso(NOW - 7190), "text": ACK}, {"ts": _iso(NOW - 7000), "text": progress}]))
    o = out["anchor"]["outcome"]
    assert o["state"] == "working" and o["progress"] == "Sign-ups are on; now checking /signup on prod."


def test_a_partial_read_never_reads_as_a_count(data, monkeypatch):
    # ios-watch-dev via gm msg_e6c71d1d (12-03): live bodies had replies_partial true while in_short said "N answers";
    # older replies may exist, so the number is a floor
    monkeypatch.setattr(A, "min_away_s", lambda: 0)
    _ledger(data, NOW - 20000, target="gm")
    three = [{"ts": f"2026-12-02T21:{10 + i:02d}:00Z", "text": f"reply {i}"} for i in range(3)]
    part = A.build(data, [], [], scan=no_secrets, agent="gm", now=NOW,
                   replies_fn=lambda a, s: {"ok": True, "replies": three, "count": 3, "answers": 3, "partial": True})
    assert part["in_short"] == "Since you last looked: at least 3 answers."
    one = A.build(data, [], [], scan=no_secrets, agent="gm", now=NOW,
                  replies_fn=lambda a, s: {"ok": True, "replies": three[:1], "count": 1, "answers": 1, "partial": True})
    assert one["in_short"] == "Since you last looked: at least 1 answer."
    whole = A.build(data, [], [], scan=no_secrets, agent="gm", now=NOW,
                    replies_fn=lambda a, s: {"ok": True, "replies": three, "count": 3, "answers": 3, "partial": False})
    assert whole["in_short"] == "Since you last looked: 3 answers."
    assert A.in_short(3) == "Since you last looked: 3 answers."


# ---- gm msg_440adb90 (12-04, Shaw on pm-intentmagic: "is still wrong") ---------------------------------------------
# His look came after his question (since 20:07:46Z > anchor 20:07:24Z). The read from his look timed out (a cold chat
# parse on a busy API), the read from his question then hit the cache that parse left and returned the answer: the
# strip said "Couldn't read this chat's replies just now." over an outcome of "done", with 2 answers since his look.

def _cold_then_warm(chat, cold_start):
    """The API as measured 20:54:22Z: the first read from `cold_start` fails (timeout), every later read answers."""
    calls, fn = [], _from(chat)

    def replies(agent, start):
        calls.append(start)
        if start == cold_start and calls.count(start) == 1:
            return None
        return fn(agent, start)
    return replies, calls


def test_a_look_after_the_question_whose_first_read_timed_out_reads_again_and_counts_the_answers(data, monkeypatch):
    monkeypatch.setattr(A, "min_away_s", lambda: 0)
    _ledger(data, NOW - 7200, target="pm-x", said="Also, remember the role based permissions issue?")
    chat = [{"ts": _iso(NOW - 7170), "text": "Yes. On Oct 30 you ruled that client / partner roles split."},
            {"ts": _iso(NOW - 5550), "text": "The Plus server deploy is 230 of 357 functions done."}]
    since = NOW - 7180
    fn, calls = _cold_then_warm(chat, since)
    out = A.build(data, [{"id": "pm-x", "state": "working"}], [], scan=no_secrets, agent="pm-x", now=NOW,
                  since=since, replies_fn=fn)
    assert out["anchor"]["outcome"]["state"] == "done"
    assert out["replies_unread"] is False and out["replies_partial"] is False
    assert out["replies_count"] == 2 and out["in_short"] == "Since you last looked: 2 answers."
    assert "Couldn't read" not in json.dumps(out)
    assert calls == [since, NOW - 7200, since]                      # look, question, look again (the cache is warm)


def test_when_only_the_question_read_answers_the_look_counts_from_it_as_a_floor(data, monkeypatch):
    monkeypatch.setattr(A, "min_away_s", lambda: 0)
    _ledger(data, NOW - 7200, target="pm-x")
    chat = [{"ts": _iso(NOW - 7170), "text": "Yes: the roles split per account."},
            {"ts": _iso(NOW - 5550), "text": "The deploy is half done."}]
    since = NOW - 7180
    wide = _from(chat)
    out = A.build(data, [], [], scan=no_secrets, agent="pm-x", now=NOW, since=since,
                  replies_fn=lambda a, s: None if s == since else wide(a, s))
    assert out["anchor"]["outcome"]["state"] == "done"
    assert out["replies_unread"] is False and out["replies_partial"] is True
    assert [r["one_line"] for r in out["replies"]] == ["The deploy is half done.", "Yes: the roles split per account."]
    assert out["in_short"] == "Since you last looked: at least 1 answer."        # turns unknown: a floor, never 0
    assert "Nothing" not in out["in_short"]


def test_a_read_that_never_answers_says_unread_and_never_nothing(data, monkeypatch):
    monkeypatch.setattr(A, "min_away_s", lambda: 0)
    _ledger(data, NOW - 7200, target="pm-x")
    out = A.build(data, [{"id": "pm-x", "state": "working"}], [], scan=no_secrets, agent="pm-x", now=NOW,
                  since=NOW - 7180, replies_fn=lambda a, s: None)
    assert out["replies_unread"] is True and out["replies_partial"] is True
    assert out["in_short"] == "Couldn't read this chat's replies just now."
    assert out["anchor"]["outcome"]["state"] == "working"            # no "done" from a read nobody got
    ok = A.build(data, [], [], scan=no_secrets, agent="pm-x", now=NOW, since=NOW - 7180, replies_fn=_from([]))
    assert ok["replies_unread"] is False
    monkeypatch.setattr(A, "min_away_s", lambda: 10 ** 9)
    held = A.build(data, [], [], scan=no_secrets, agent="pm-x", now=NOW, replies_fn=_from([]))
    assert held["show"] is False and held["replies_unread"] is False


def test_without_a_look_a_failed_first_read_is_answered_by_the_second_and_not_asked_a_third_time(data, monkeypatch):
    monkeypatch.setattr(A, "min_away_s", lambda: 0)
    _ledger(data, NOW - 7200, target="pm-x")
    fn, calls = _cold_then_warm([{"ts": _iso(NOW - 7170), "text": FINAL}], NOW - 7200)
    out = A.build(data, [], [], scan=no_secrets, agent="pm-x", now=NOW, replies_fn=fn)
    assert calls == [NOW - 7200, NOW - 7200]
    assert out["replies_unread"] is False and out["replies_count"] == 1 and out["anchor"]["outcome"]["state"] == "done"


# ---- gm 12-06: the Outcome quoted a later mail-turn reply, not the answer to his ask -------------------------------
# He asked gm for a draft; gm answered with it in the turn his message opened. Two later turns (an alarm-digest mail and
# a disk alert) each drew a reply. The strip showed "done" with the alarm-digest line, and the draft was nowhere on it.
# The API now says each reply's turn and what opened it; the Outcome is the closing reply of the FIRST turn that answers
# him (one he opened, or for a card answer the line relaying it), never the newest reply.

DRAFT = "Draft, written as a reply-all to the thread: Subject: re: the venue dates."
MAIL_1 = "This is the routine 6-hour repeat of the disk alert. The disk is steady at 91%."
MAIL_2 = "The daily alarm digest had nothing new: it was mostly the routine seat-swap notices."


def _turns(rows):
    """Chat rows (seconds before NOW, text, turn, opener) as the API's replies, oldest first."""
    return [{"ts": _iso(NOW - s), "text": t, "turn": n, "opener": o} for s, t, n, o in rows]


def test_the_outcome_is_the_answer_to_his_ask_not_a_later_mail_turn_reply(data, monkeypatch):
    monkeypatch.setattr(A, "min_away_s", lambda: 0)
    _ledger(data, NOW - 9000, target="gm", said="Draft a reply to the venue thread")
    chat = _turns([(8990, DRAFT, 1, "person"), (6600, MAIL_1, 2, "relay"), (4700, MAIL_2, 3, "relay")])
    out = A.build(data, [{"id": "gm", "state": "idle", "last_used_ts": NOW - 4700}], [], scan=no_secrets, agent="gm",
                  now=NOW, replies_fn=_from(chat))
    o = out["anchor"]["outcome"]
    assert o["state"] == "done", o
    assert o["answer"] == A.one_line(DRAFT) and o["answered_at"] == _iso(NOW - 8990)
    assert len(out["replies"]) == 3, "the rows stay complete: every reply the chat drew"


def test_the_answer_is_the_closing_reply_of_his_turn_after_an_ack_turn(data, monkeypatch):
    monkeypatch.setattr(A, "min_away_s", lambda: 0)
    _ledger(data, NOW - 9000, target="gm")
    chat = _turns([(8990, ACK, 1, "person"),                         # the ack closes the turn his message opened
                   (8900, "Reading the thread first.", 2, "person"),  # "continue": a line mid-turn, then the answer
                   (8800, FINAL, 2, "person"),
                   (6000, MAIL_2, 3, "task")])
    o = A.build(data, [{"id": "gm", "state": "working"}], [], scan=no_secrets, agent="gm", now=NOW,
                replies_fn=_from(chat))["anchor"]["outcome"]
    assert (o["state"], o["answer"], o["answered_at"]) == ("done", A.one_line(FINAL), _iso(NOW - 8800))


def test_mail_turn_replies_alone_never_read_as_his_answer(data, monkeypatch):
    monkeypatch.setattr(A, "min_away_s", lambda: 0)
    _ledger(data, NOW - 9000, target="gm")
    chat = _turns([(6600, MAIL_1, 4, "relay"), (4700, MAIL_2, 5, "system")])
    out = A.build(data, [{"id": "gm", "state": "working"}], [], scan=no_secrets, agent="gm", now=NOW,
                  replies_fn=_from(chat))
    o = out["anchor"]["outcome"]
    assert o["state"] == "working" and "answer" not in o and "progress" not in o
    assert out["replies_count"] == 2


def test_an_ack_only_turn_of_his_is_progress_while_mail_turns_answer_nothing(data, monkeypatch):
    monkeypatch.setattr(A, "min_away_s", lambda: 0)
    _ledger(data, NOW - 9000, target="gm")
    chat = _turns([(8990, ACK, 1, "person"), (6600, MAIL_1, 2, "relay")])
    o = A.build(data, [{"id": "gm", "state": "idle", "last_used_ts": NOW - 100}], [], scan=no_secrets, agent="gm",
                now=NOW, replies_fn=_from(chat))["anchor"]["outcome"]
    assert o["state"] == "working" and o["progress"] == A.one_line(ACK)


@pytest.mark.parametrize("opener,answers", [("approval", True), ("decision", True), ("questionnaire", True),
                                            ("human_task", True), ("person", True), ("relay", False),
                                            ("task", False), ("system", False)])
def test_which_turns_answer_a_message_and_a_card_answer(opener, answers):
    rows = [{"ts": "t", "text": FINAL, "turn": 1, "opener": opener}]
    assert bool(A._answering_turns(rows, "answer")) is answers
    assert bool(A._answering_turns(rows, "message")) is (opener == "person")


def test_replies_without_turns_from_an_older_api_keep_the_old_rule(data, monkeypatch):
    monkeypatch.setattr(A, "min_away_s", lambda: 0)
    _ledger(data, NOW - 9000, target="gm")
    chat = [{"ts": _iso(NOW - 8990), "text": DRAFT}, {"ts": _iso(NOW - 4700), "text": MAIL_2}]
    o = A.build(data, [{"id": "gm", "state": "working"}], [], scan=no_secrets, agent="gm", now=NOW,
                replies_fn=_from(chat))["anchor"]["outcome"]
    assert o["state"] == "done" and o["answer"] == A.one_line(MAIL_2)


def test_the_answer_kept_ahead_of_fifty_later_mail_replies_is_the_outcome(data, monkeypatch):
    # codex-gm on #879: the route keeps the newest 50 plus the closing reply of the first answering turns; the Outcome
    # reads that kept reply, not "working".
    monkeypatch.setattr(A, "min_away_s", lambda: 0)
    _ledger(data, NOW - 9000, target="gm")
    rows = [(8990, DRAFT, 1, "person")] + [(8000 - i * 60, f"Alert {i} handled.", 2 + i, "relay") for i in range(50)]
    o = A.build(data, [{"id": "gm", "state": "working"}], [], scan=no_secrets, agent="gm", now=NOW,
                replies_fn=_from(_turns(rows)))["anchor"]["outcome"]
    assert (o["state"], o["answer"]) == ("done", A.one_line(DRAFT))


# ---- the Now tray (contract now-tray v1..v1.4, step 1) ------------------------------------------------------------

AWAY = 1800                    # min_away_s for every tray test (passed in: no config read)
NOW = T0 + 100_000


def _tray(d, agents=(), cards=(), now=NOW, **kw):
    kw.setdefault("min_away", AWAY)
    return A.tray(d, list(agents), list(cards), scan=no_secrets, now=now, **kw)


def _ids(t):
    return [it["id"] for it in t["items"]]


def _card_row(cid, *, agent="dev", created=NOW - 600, kind=None, summary=None, feature=None, evidence=None,
              question="ship it?", risk=None, blocks=None):
    return {"id": cid, "from_agent": agent, "question": question, "created_at": _iso(created), "kind": kind,
            "summary": summary, "feature": feature, "evidence": None if evidence is None else json.dumps(evidence),
            "risk_level": risk, "blocks_what": blocks, "menu": None}


def _stuck_row(cid, **kw):
    """A card an agent is stopped on under the tray's card rule: a human_task that blocks something."""
    return _card_row(cid, kind="human_task", blocks="the release", **kw)


def _done_task(d, tid, at, title="ship the tray", who="dev"):
    con = sqlite3.connect(d / "state" / "tasks.db")
    con.execute("INSERT INTO tasks VALUES (?,?,?,?,?)", (tid, title, "done", who, _iso(at)))
    con.commit(); con.close()


def _person_ask(d, at, target="dev", said="build the tray"):
    _ledger(d, at, target=target, said=said, device="dev1:iPhone", surface="phone")


# -- last look and the return window --

def test_one_last_look_for_every_device_and_the_device_is_what_the_caller_passed(data):
    assert A.get_look(data) == {"last_look": None, "device": None}
    got = A.record_look(data, "foreground", device="dev1:iPhone", now=NOW, min_away=AWAY)
    assert got == {"last_look": _iso(NOW), "device": "dev1:iPhone"}
    A.record_look(data, "tray_open", device=None, now=NOW + 5, min_away=AWAY)      # the web (fleet bearer)
    assert A.get_look(data) == {"last_look": _iso(NOW + 5), "device": None}
    with pytest.raises(ValueError):
        A.record_look(data, "peek", now=NOW, min_away=AWAY)


def test_a_read_opens_a_return_after_min_away_with_since_the_previous_look(data):
    A.record_look(data, "foreground", now=NOW - AWAY + 10, min_away=AWAY)
    t = _tray(data)
    assert t["returning"] is False and t["return"] is None            # 29:50 away: not a return
    A.record_look(data, "foreground", now=NOW - AWAY - 100, min_away=AWAY)   # (a look further back)
    t = _tray(data, now=NOW + 1)
    assert t["returning"] is True and t["return"]["since"] == _iso(NOW - AWAY - 100)
    assert t["last_look"] == _iso(NOW - AWAY - 100)


def test_no_look_ever_is_no_return(data):
    t = _tray(data)
    assert t["returning"] is False and t["last_look"] is None and t["state_hint"] == "minimized" and t["count"] == 0


@pytest.mark.parametrize("order", ["read_then_look", "look_then_read"])
def test_the_away_section_survives_either_order_of_read_and_look(data, order):
    """v1.1: the client renders from GET then POSTs a foreground look; either order keeps the away section."""
    left = NOW - 3 * 3600
    A.record_look(data, "close", now=left, min_away=AWAY)
    _done_task(data, "t1", NOW - 3600)
    if order == "read_then_look":
        first = _tray(data)
        assert first["returning"] and "away:task:t1" in _ids(first)
        A.record_look(data, "foreground", now=NOW + 1, min_away=AWAY)
    else:
        A.record_look(data, "foreground", now=NOW, min_away=AWAY)
    t = _tray(data, now=NOW + 2)
    assert t["returning"] is True and t["return"]["since"] == _iso(left) and t["state_hint"] == "large"
    assert _ids(t)[0] == "away:task:t1" and t["items"][0]["section"] == "away" and t["items"][0]["new"] is True
    A.record_look(data, "tray_open", now=NOW + 3, min_away=AWAY)           # tray_open keeps it too
    assert _tray(data, now=NOW + 4)["returning"] is True


@pytest.mark.parametrize("reason", ["send", "chat", "close"])
def test_send_chat_and_close_close_the_return(data, reason):
    A.record_look(data, "close", now=NOW - 3 * 3600, min_away=AWAY)
    _done_task(data, "t1", NOW - 3600)
    assert _tray(data)["returning"] is True
    A.record_look(data, reason, now=NOW + 1, min_away=AWAY)
    t = _tray(data, now=NOW + 2)
    assert t["returning"] is False and "away:task:t1" not in _ids(t)


def test_a_return_left_open_is_replaced_by_the_next_absence(data):
    A.record_look(data, "close", now=NOW - 3 * 3600, min_away=AWAY)
    first = _tray(data)["return"]
    A.record_look(data, "foreground", now=NOW + 10, min_away=AWAY)        # he looked, never sent or closed
    later = NOW + 10 + 2 * 3600
    t = _tray(data, now=later)
    assert t["returning"] and t["return"]["id"] != first["id"] and t["return"]["since"] == _iso(NOW + 10)


def test_a_peek_computes_the_return_but_never_stores_it(data):
    A.record_look(data, "close", now=NOW - 3 * 3600, min_away=AWAY)
    assert _tray(data, write=False)["returning"] is True
    assert not (data / "state" / "away-return.json").exists()


# -- acts --

def test_dismiss_done_and_less_like_this_hide_an_item_snooze_until_it_ends(data):
    cards = [_stuck_row(f"apr_{k}") for k in "abcd"]
    agents = [{"id": "dev", "state": "idle"}]
    assert sorted(_ids(_tray(data, agents, cards))) == [f"card:apr_{k}" for k in "abcd"]
    A.record_act(data, "card:apr_a", "dismiss", now=NOW)
    A.record_act(data, "card:apr_b", "done", now=NOW)
    A.record_act(data, "card:apr_c", "less_like_this", now=NOW)
    got = A.record_act(data, "card:apr_d", "snooze", until="1h", now=NOW)
    assert got["state"] == "snoozed" and got["until"] == _iso(NOW + 3600)
    assert _ids(_tray(data, agents, cards, now=NOW + 60)) == []
    assert _ids(_tray(data, agents, cards, now=NOW + 3601)) == ["card:apr_d"]
    log = [json.loads(l) for l in (data / "state" / "away-tray-acts.jsonl").read_text().splitlines()]
    assert [(r["item_id"], r["type"], r["action"]) for r in log][0] == ("card:apr_a", "card", "dismiss")


def test_accept_offer_keeps_the_item_and_shows_it_in_progress(data):
    A.record_act(data, "card:apr_a", "accept_offer", device="dev1:iPhone", now=NOW)
    [it] = _tray(data, [{"id": "dev", "state": "idle"}], [_stuck_row("apr_a")])["items"]
    assert it["progress"]["state"] == "in_progress" and it["progress"]["line"] == "in progress · dev"


def test_snooze_presets_read_in_his_zone():
    tz = "Etc/GMT+5"                                                        # a synthetic UTC-5 zone
    noon = A.epoch("2026-12-31T17:00:00Z")                                  # 12:00 local
    assert A.snooze_until("tonight", noon, tz) == A.epoch("2027-01-01T01:00:00Z")      # 20:00 local
    assert A.snooze_until("tomorrow", noon, tz) == A.epoch("2027-01-01T13:00:00Z")     # 08:00 local
    late = A.epoch("2027-01-01T03:00:00Z")                                  # 22:00 local: tonight is over
    assert A.snooze_until("tonight", late, tz) == A.epoch("2027-01-01T13:00:00Z")
    assert A.snooze_until("2027-01-01T00:00:00Z", noon, tz) == A.epoch("2027-01-01T00:00:00Z")


@pytest.mark.parametrize("kw", [
    dict(item_id="nope", action="dismiss"), dict(item_id="card:../x", action="dismiss"),
    dict(item_id="card:a", action="explode"), dict(item_id="card:a", action="done", reason="dropped"),
    dict(item_id="card:a", action="dismiss", reason="Not Mine!"), dict(item_id="card:a", action="snooze", until="soon"),
    dict(item_id="card:a", action="snooze", until="2020-01-01T00:00:00Z"),
    dict(item_id="card:a", action="snooze", until="2026-12-31T10:00:00"),     # unzoned
    dict(item_id="card:a", action="dismiss", until="1h"),
])
def test_a_bad_act_is_refused_and_writes_nothing(data, kw):
    with pytest.raises(ValueError):
        A.record_act(data, kw.pop("item_id"), kw.pop("action"), now=NOW, **kw)
    assert not (data / "state" / "away-tray-acts.json").exists()


def test_dismiss_reasons_are_kept_for_the_register_rows(data):
    got = A.record_act(data, "obligation:obl_1", "dismiss", reason="not_mine", now=NOW)
    assert got["reason"] == "not_mine" and got["state"] == "dismissed"


# -- sources --

def test_away_items_come_only_on_a_return_and_only_after_its_since(data):
    A.record_look(data, "close", now=NOW - 3 * 3600, min_away=AWAY)
    _done_task(data, "old", NOW - 4 * 3600)
    _done_task(data, "new", NOW - 3600)
    con = sqlite3.connect(data / "state" / "tasks.db")
    con.execute("INSERT INTO messages VALUES ('m1','dev-g3','operator','tray is ready',?)", (_iso(NOW - 1800),))
    con.commit(); con.close()
    t = _tray(data)
    assert _ids(t) == ["away:msg:m1", "away:task:new"]
    msg = t["items"][0]
    assert msg["agent"] == "dev" and msg["refs"] == {"msg_id": "m1"} and msg["why"] == "message to you · 30 min ago"
    assert msg["score"] == sum(v for k, v in msg["score_parts"].items() if k != "rule")
    A.record_look(data, "send", now=NOW + 1, min_away=AWAY)
    assert _ids(_tray(data, now=NOW + 2)) == []                            # not returning: no away section


# -- the card rule (gm 12-31): the tray's own predicate, at most 5 cards, the rest in one card_fold item --

C_NOW = A.epoch("2026-12-31T19:00:00Z")


def _rules(t):
    """{card id: admitting rule} of the card items served."""
    return {it["id"]: it["score_parts"]["rule"] for it in t["items"] if it["type"] == "card"}


def _fold(t):
    got = [it for it in t["items"] if it["type"] == "card_fold"]
    return got[0] if got else None


def _menu_row(cid, bridge=None, origin=None, **kw):
    menu = {"question": "Go?", "options": [{"n": "1", "label": "Yes"}]}
    if bridge is not None:
        menu["bridge"] = bridge
    return dict(_card_row(cid, kind="menu", **kw), menu=json.dumps(menu), origin=origin)


def test_rule_stuck_is_a_prompt_a_waiting_gate_hold_a_blocking_task_or_a_live_menu(data):
    agents = [{"id": "dev", "state": "idle"}]
    c = dict(created=C_NOW - 600)
    stuck = [dict(_card_row("perm:dev:1", **c), menu=json.dumps({"options": [{"n": "1", "label": "Allow"}]})),
             _menu_row("apr_permmenu", bridge={"permission": True}, **c),
             _menu_row("apr_gatewait", bridge={"kind": "gate", "hold_id": "h_wait", "permission": True}, **c),
             _stuck_row("apr_task", **c),
             _menu_row("apr_live", origin="menu_bridge", **c),
             _menu_row("apr_headless", bridge={"kind": "headless"}, **c)]
    not_stuck = [_card_row("apr_plain", **c),                                  # idle seat, but nothing names it
                 _menu_row("apr_cardmenu", **c),                               # a structured card menu: nobody parked
                 _menu_row("apr_gateopen", bridge={"kind": "gate", "hold_id": "h_open", "permission": True}, **c),
                 _card_row("apr_noblock", kind="human_task", **c),
                 dict(_stuck_row("apr_commit", **c), feature="commitment")]
    t = _tray(data, agents, stuck + not_stuck, now=C_NOW, gate_holds={"h_wait": "waiting", "h_open": "open"})
    want = ["perm:dev:1", "apr_permmenu", "apr_gatewait", "apr_task", "apr_live", "apr_headless"]
    got = _rules(t)
    assert len(got) == A.CARD_TRAY_MAX and set(got.values()) == {"stuck"}
    assert set(got) < {f"card:{k}" for k in want}
    assert _fold(t)["more"]["total"] == len(not_stuck) + 1                    # the sixth stuck card overflows
    # without the cap's pressure: none of the others is admitted (an idle seat alone admits nothing)
    t2 = _tray(data, agents, not_stuck, now=C_NOW, gate_holds={"h_open": "open"})
    assert _rules(t2) == {} and _fold(t2)["more"]["total"] == len(not_stuck)
    by = {it["id"]: it for it in t["items"]}
    assert by["card:apr_task"]["why"] == "dev is waiting on you · waiting 10 min"            # rule (ii) only
    assert not any("stopped" in it["why"] for it in t["items"])
    assert by["card:apr_task"]["actions"][0] == {"id": "open", "label": "Answer", "method": "GET",
                                                 "path": "/approvals/apr_task", "body": None}
    # attention_items._blocking is unchanged: it still calls the plain approval and the card menu blocking
    import attention_items as AI
    ctx = AI.Ctx(person="operator", agent_states={"dev": "idle"})
    assert AI._blocking(_card_row("apr_plain"), "decision", ctx) and AI._blocking(_menu_row("apr_m"), "decision", ctx)


def test_only_a_stuck_card_says_its_seat_waits_on_you_and_never_twice(data):
    """gm msg_6408161c: "<seat> is waiting on you" for rule (ii) alone; a stuck card with a near decide-by keeps that one
    seat clause; an idle seat's card admitted by another rule says the seat will do it once you answer."""
    soon = "Decide by: " + A.iso(C_NOW + 3600) + " · If no answer: x"
    both = _stuck_row("apr_both", created=C_NOW - 600, summary=soon)
    idle = _card_row("apr_idle", created=C_NOW - 600, summary=soon)
    t = _tray(data, [{"id": "dev", "state": "idle"}], [both, idle], now=C_NOW)
    by = {it["id"]: it["why"] for it in t["items"]}
    assert by["card:apr_both"] == "dev is waiting on you · waiting 10 min · decide by · in 1 h"
    assert by["card:apr_idle"] == "decide by · in 1 h · dev will do it once you answer"
    assert not any("stopped" in w for w in by.values())


def test_rule_decide_by_is_within_two_hours_or_overdue_less_than_a_day(data):
    def due(cid, at):
        return _card_row(cid, agent="busy", created=C_NOW - 90_000, summary=f"Decide by: {A.iso(at)} · If no answer: x")
    cards = [due("apr_in1h", C_NOW + 3600), due("apr_in3h", C_NOW + 3 * 3600),
             due("apr_over1h", C_NOW - 3600), due("apr_over25h", C_NOW - 25 * 3600)]
    t = _tray(data, [{"id": "busy", "state": "working"}], cards, now=C_NOW)
    assert _rules(t) == {"card:apr_in1h": "decide_by", "card:apr_over1h": "decide_by"}
    by = {it["id"]: it for it in t["items"]}
    assert by["card:apr_in1h"]["due_at"] == A.iso(C_NOW + 3600) and "decide by · in 1 h" in by["card:apr_in1h"]["why"]
    assert by["card:apr_over1h"]["why"] == "overdue 1 h · busy will do it once you answer"
    assert _fold(t)["more"]["total"] == 2


def _chat(rows):
    calls = []

    def fn(agent, start):
        calls.append((agent, start))
        mine = rows.get(agent) if isinstance(rows, dict) else rows
        return {"ok": True, "replies": mine or [], "count": len(mine or []), "partial": False}
    fn.calls = calls
    return fn


def _reply(text, ago, turn=1, opener="person"):
    return {"ts": A.iso(C_NOW - ago), "text": text, "turn": turn, "opener": opener}


def test_rule_told_you_is_its_id_full_or_short_in_a_reply_to_him_in_the_last_day(data):
    old = dict(created=C_NOW - 5 * 86400)                                     # any age: he was told
    cards = [_card_row("apr_aaaaaaaa_00000001", agent="busy", **old), _card_row("apr_bbbbbbbb_00000002", agent="busy", **old),
             _card_row("apr_cccccccc_00000003", agent="busy", **old), _card_row("apr_dddddddd_00000004", agent="busy", **old),
             _card_row("apr_eeeeeeee_00000005", agent="busy", **old)]
    rows = [_reply("Card apr_aaaaaaaa_00000001 is on your phone.", 3600),        # full id, his turn
            _reply("Answer **apr_bbbbbbbb** when you can.", 7200, turn=2, opener="approval"),   # short id, a card answer
            _reply("apr_cccccccc is waiting.", 90_000, turn=0),                  # older than a day
            _reply("Filed apr_dddddddd for gm.", 600, turn=3, opener="agent"),   # a mail turn: not a reply to him
            _reply("see apr_eeeeeeee0 and apr_eeeeeeee_00000009", 600, turn=4)]   # a longer hex, another card's full id
    fn = _chat(rows)
    t = _tray(data, [{"id": "busy", "state": "working"}], cards, now=C_NOW, replies_fn=fn)
    assert _rules(t) == {"card:apr_aaaaaaaa_00000001": "told_you", "card:apr_bbbbbbbb_00000002": "told_you"}
    by = {it["id"]: it for it in t["items"]}
    assert by["card:apr_aaaaaaaa_00000001"]["why"] == "in a reply to you · busy will do it once you answer"
    assert _fold(t)["more"]["total"] == 3
    # one read per seat, from the hour a day ago: the reads inside the gateway's replies cache share one key
    assert fn.calls == [("busy", (C_NOW - 86400) // 3600 * 3600)]
    _tray(data, [{"id": "busy", "state": "working"}], cards, now=C_NOW + 1200, replies_fn=fn)
    assert fn.calls[1] == fn.calls[0]
    # a read that fails keeps the seat's last evidence (review #1023 r1: no flapping on a miss)
    assert _rules(_tray(data, [{"id": "busy", "state": "working"}], cards, now=C_NOW + 1800,
                        replies_fn=lambda a, s: None)) == _rules(t)
    # with no evidence ever read, unreadable replies admit nothing by these rules (and fail nothing)
    A._card_chat.clear()
    assert _rules(_tray(data, [{"id": "busy", "state": "working"}], cards, now=C_NOW,
                        replies_fn=lambda a, s: None)) == {}


def test_rule_waiting_seat_is_a_young_card_its_idle_seat_named_in_its_last_turn(data):
    young = dict(created=C_NOW - 3600)
    cards = [_card_row("apr_11111111_1", agent="idle1", **young),            # idle, last turn names it: in
             _card_row("apr_22222222_2", agent="busy", **young),             # its seat is working: out
             _card_row("apr_33333333_3", agent="idle2", **young),            # named only in an earlier turn: out
             _card_row("apr_44444444_4", agent="idle3", created=C_NOW - 90_000)]   # older than a day: out
    chats = {"idle1": [_reply("Posted apr_11111111 for gm; waiting on it.", 300, turn=5, opener="agent")],
             "busy": [_reply("Posted apr_22222222, waiting.", 300, turn=5, opener="agent")],
             "idle2": [_reply("Posted apr_33333333.", 900, turn=4, opener="agent"),
                       _reply("Moving on to the next bug.", 300, turn=5, opener="agent")],
             "idle3": [_reply("Still waiting on apr_44444444.", 300, turn=9, opener="agent")]}
    agents = [{"id": "idle1", "state": "idle"}, {"id": "busy", "state": "working"},
              {"id": "idle2", "state": "idle"}, {"id": "idle3", "state": "waiting"}]
    t = _tray(data, agents, cards, now=C_NOW, replies_fn=_chat(chats))
    assert _rules(t) == {"card:apr_11111111_1": "waiting_seat"}
    assert [it["why"] for it in t["items"] if it["type"] == "card"] == \
        ["asked 1 h ago · idle1 will do it once you answer"]                   # an idle seat is never "waiting on you"
    assert _fold(t)["more"]["total"] == 3


def test_at_most_five_cards_ranked_stuck_decide_by_told_you_waiting_seat_then_newest(data):
    agents = [{"id": "dev", "state": "idle"}]
    soon = "Decide by: " + A.iso(C_NOW + 1800) + " · If no answer: x"
    cards = [_card_row("apr_a0000001_1", created=C_NOW - 100),                        # waiting_seat, newest of all
             _card_row("apr_a0000002_2", created=C_NOW - 200),                        # told_you
             _card_row("apr_a0000003_3", created=C_NOW - 300),                        # told_you, older
             _card_row("apr_a0000004_4", created=C_NOW - 400, summary=soon),          # decide_by
             _card_row("apr_a0000005_5", created=C_NOW - 500, summary=soon),          # decide_by, older
             _stuck_row("apr_a0000006_6", created=C_NOW - 80_000, risk="high"),      # stuck (not a chore), oldest
             _card_row("apr_a0000007_7", created=C_NOW - 700)]                        # no rule
    rows = [_reply("apr_a0000002 and apr_a0000003 are on your phone.", 600, turn=1),
            _reply("Posted apr_a0000001, waiting.", 60, turn=2, opener="agent")]
    t = _tray(data, agents, cards, now=C_NOW, replies_fn=_chat(rows))
    assert _rules(t) == {"card:apr_a0000006_6": "stuck", "card:apr_a0000004_4": "decide_by",
                         "card:apr_a0000005_5": "decide_by", "card:apr_a0000002_2": "told_you",
                         "card:apr_a0000003_3": "told_you"}
    assert _fold(t)["more"]["total"] == 2                                             # the waiting_seat one and the rest
    # a dismissed admitted card frees its place for the next by rank, and leaves the fold
    A.record_act(data, "card:apr_a0000006_6", "dismiss", now=C_NOW)
    t = _tray(data, agents, cards, now=C_NOW, replies_fn=_chat(rows))
    assert "card:apr_a0000001_1" in _rules(t) and len(_rules(t)) == 5 and _fold(t)["more"]["total"] == 1
    # inside one rank, the newest win the places (bare stuck rows: all device chores, one rank)
    many = [_stuck_row(f"apr_b000000{n}_{n}", created=C_NOW - n * 600) for n in (3, 1, 7, 5, 2, 6, 4)]
    assert set(_rules(_tray(data, agents, many, now=C_NOW))) == {f"card:apr_b000000{n}_{n}" for n in range(1, 6)}
    # an agent scope caps that seat's cards and folds only that seat's rest
    t = _tray(data, agents, cards + [_card_row("apr_other", agent="other")], now=C_NOW, replies_fn=_chat(rows),
              agent="dev")
    assert len(_rules(t)) == 5 and _fold(t)["more"]["total"] == 1 and _fold(t)["agent"] == "dev"


def test_the_fold_counts_every_other_card_never_a_promise_card_folded_into_obligations(data):
    soon = "Decide by: " + A.iso(C_NOW + 1800) + " · If no answer: it stays on your list"
    promise = _card_row("apr_p1", kind="human_task", feature="post_call_promises", summary=soon, blocks="Ana",
                        evidence={"obligations": ["obl_1"], "call_id": "c1"})
    plain = [_card_row(f"apr_f{n}", agent="busy", created=C_NOW - n * 60) for n in range(1, 8)]
    q = dict(_card_row("qnr_1"), kind="questionnaire")
    lineage = _card_row("apr_lin", question="moved to generation 12")
    t = _tray(data, [{"id": "busy", "state": "working"}], plain + [promise, q, lineage], now=C_NOW)
    fold = _fold(t)
    assert _rules(t) == {} and fold["more"] == {"total": 7} and fold["title"] == "Cards waiting (7)"
    assert fold["card_fold"] == {"total": 7}                  # the contract's field (v1.7), what the clients decode
    assert "card:apr_p1" not in _ids(t) and fold["why"] == "busy 7"


def test_the_fold_is_last_off_the_badge_and_opens_the_approvals_list(data):
    agents = [{"id": "dev", "state": "idle"}]
    cards = [_stuck_row("apr_s1")] + [_card_row(f"apr_w{n}") for n in range(3)]
    extra = [_it("backlog:obligations", 99), _it("obligation:o1", 1)]
    t = _tray(data, agents, cards, extra_items=extra, now=C_NOW)
    assert _ids(t)[-2:] == [A.CARD_FOLD_ID, "backlog:obligations"] and A.CARD_FOLD_ID == "card_fold:waiting"
    assert t["count"] == 2                                                      # the stuck card and the obligation
    fold = _fold(t)
    assert fold["score"] == 0 and fold["score_parts"]["rule"] is None and fold["section"] == "now"
    assert fold["actions"] == [{"id": "open", "label": "See all", "method": "GET", "path": "/pending-approvals",
                                "body": None}]
    assert fold["link"] == {"kind": "url", "id": "approvals", "url": "/pending-approvals"}
    assert A.fingerprint(t)["count"] == 2
    # alone, it is what the badge counts; an act cannot hide it (it is not an item a card act names)
    t = _tray(data, [{"id": "dev", "state": "working"}], [_card_row("apr_w0")], now=C_NOW)
    assert _ids(t) == [A.CARD_FOLD_ID] and t["count"] == 1
    present = A.item_ids(data, agents, cards, scan=no_secrets, now=C_NOW, min_away=AWAY)
    assert A.CARD_FOLD_ID not in present and {f"card:apr_w{n}" for n in range(3)} <= present


# -- review #1023 r1 --

def test_the_peek_agrees_with_the_last_real_read_on_a_miss_a_partial_read_and_the_hour_rollover(data):
    """HIGH: the card rule's chat evidence is one in-process cache per seat that real reads refresh; the peek
    (card_reads False) reads no chat and never drops a card because a replies read missed, came back partial, or the
    read's start key rolled over to the next hour."""
    hour = C_NOW // 3600 * 3600 + 3600                     # the read's start key rolls over here
    now = hour - 10
    agents = [{"id": "idle1", "state": "idle"}, {"id": "busy", "state": "working"}]
    cards = [_card_row("apr_1a2b3c4d_1", agent="idle1", created=now - 600),     # waiting_seat
             _card_row("apr_5e6f7a8b_2", agent="busy", created=now - 9000),     # told_you
             _card_row("apr_9c0d1e2f_3", agent="busy", created=now - 9000)]     # folded
    chats = {"idle1": [{"ts": A.iso(now - 60), "text": "Posted apr_1a2b3c4d; waiting.", "turn": 3, "opener": "agent"}],
             "busy": [{"ts": A.iso(now - 3600), "text": "apr_5e6f7a8b is on your phone.", "turn": 2,
                       "opener": "person"}]}

    def partial(agent, start):                               # the API's newest-400 cut: never in the replies cache
        return {"ok": True, "replies": chats[agent], "count": 1, "partial": True}
    real = _tray(data, agents, cards, now=now, replies_fn=partial)
    assert _rules(real) == {"card:apr_1a2b3c4d_1": "waiting_seat", "card:apr_5e6f7a8b_2": "told_you"}
    assert A.fingerprint(real) == {"version": 1, "top_id": real["items"][0]["id"], "count": 2, "card_fold": 1}
    reads = []

    def miss(agent, start):
        reads.append(agent)
        return None
    for later in (now + 5, now + 20):                        # before and after the hour's rollover
        peek = _tray(data, agents, cards, now=later, replies_fn=miss, write=False, card_reads=False)
        assert A.fingerprint(peek) == A.fingerprint(real) and _ids(peek) == _ids(real)
    assert reads == []                                       # the peek never reads a chat
    # a real read past CARD_CHAT_FRESH_S whose reads all miss tries them and keeps the same evidence
    again = _tray(data, agents, cards, now=now + A.CARD_CHAT_FRESH_S + 20, replies_fn=miss)
    assert sorted(reads) == ["busy", "idle1"] and A.fingerprint(again) == A.fingerprint(real)


def test_rule_told_you_reads_the_chat_seat_for_another_seats_card(data, monkeypatch):
    """MEDIUM: gm naming another seat's card to him (by its short id) admits it; one extra read, the chat seat first."""
    monkeypatch.delenv("VOICE_BRAIN_SESSION", raising=False)
    old = dict(agent="busy", created=C_NOW - 5 * 86400)
    cards = [_card_row("apr_0a0b0c0d_7", **old), _card_row("apr_0e0f0a0b_8", **old)]
    chats = {"gm": [_reply("busy filed apr_0a0b0c0d for you; it is waiting.", 1800, turn=4)],
             "busy": [_reply("Working on the migration.", 600, turn=2, opener="agent")]}
    agents = [{"id": "gm", "state": "working"}, {"id": "busy", "state": "working"}]
    fn = _chat(chats)
    t = _tray(data, agents, cards, now=C_NOW, replies_fn=fn)
    assert _rules(t) == {"card:apr_0a0b0c0d_7": "told_you"} and _fold(t)["more"]["total"] == 1
    assert [a for a, _ in fn.calls] == ["gm", "busy"]
    # no live chat seat: it is not read, and nothing relays
    A._card_chat.clear()
    fn = _chat(chats)
    assert _rules(_tray(data, agents[1:], cards, now=C_NOW, replies_fn=fn)) == {}
    assert [a for a, _ in fn.calls] == ["busy"]
    # the chat seat is the gateway's VOICE_BRAIN_SESSION
    A._card_chat.clear()
    monkeypatch.setenv("VOICE_BRAIN_SESSION", "relay")
    fn = _chat({"relay": chats["gm"], "busy": chats["busy"]})
    t = _tray(data, [{"id": "relay", "state": "idle"}] + agents[1:], cards, now=C_NOW, replies_fn=fn)
    assert _rules(t) == {"card:apr_0a0b0c0d_7": "told_you"} and [a for a, _ in fn.calls] == ["relay", "busy"]


def test_the_admitted_cards_are_served_by_score_the_caps_rank_only_admits(data):
    """The ranking ticket (gm msg_0a315fa6) replaced review #1023 r1's slot refill: the cap's rank (stuck > decide_by >
    told_you > waiting_seat, then newest) picks which cards pass CARD_TRAY_MAX; the served order is the score's."""
    agents = [{"id": "dev", "state": "idle"}, {"id": "busy", "state": "working"}]
    due = "Decide by: " + A.iso(C_NOW + 6900) + " · If no answer: x"            # 1 h 55 min left: urgency 7
    cards = [_stuck_row("apr_0000aaaa_1", agent="busy", created=C_NOW - 60),          # a bare stuck chore: urgency 10
             _card_row("apr_0000bbbb_2", agent="busy", created=C_NOW - 120, summary=due),
             _card_row("apr_0000cccc_3", agent="busy", created=C_NOW - 180),          # told_you: urgency 20
             _card_row("apr_0000dddd_4", agent="dev", created=C_NOW - 240)]           # waiting_seat: urgency 15
    chats = {"busy": [_reply("apr_0000cccc is on your phone.", 600, turn=1)],
             "dev": [_reply("Filed apr_0000dddd; waiting on it.", 60, turn=2, opener="agent")]}
    t = _tray(data, agents, cards, extra_items=[_it("obligation:o1", 48)], now=C_NOW, replies_fn=_chat(chats))
    served = [it for it in t["items"] if it["type"] == "card"]
    assert [it["score_parts"]["rule"] for it in served] == ["told_you", "waiting_seat", "stuck", "decide_by"]
    assert [it["score"] for it in served] == sorted((it["score"] for it in served), reverse=True)
    assert _ids(t).index("obligation:o1") == 2                                  # 55, 50, then the 48 item
    # the cap's rank inside one rule is still newest first: of six stuck cards (risk high, so not chores) the five
    # newest pass the cap and the oldest goes into the fold
    many = [_stuck_row(f"apr_0000eee{n}_{n}", created=C_NOW - (7 - n) * 60, risk="high") for n in range(1, 7)]
    t = _tray(data, agents, many, now=C_NOW)
    assert sorted(it["id"] for it in t["items"] if it["type"] == "card") == \
        [f"card:apr_0000eee{n}_{n}" for n in range(2, 7)]
    assert next(it for it in t["items"] if it["type"] == "card_fold")["card_fold"] == {"total": 1}


def test_stuck_chores_never_push_an_overdue_decide_by_card_into_the_fold(data):
    """Review r1 (ranking ticket): a chore capped at STUCK_CHORE_URGENCY ranks after every rule for the cap too."""
    agents = [{"id": "dev", "state": "idle"}]
    chores = [_stuck_row(f"apr_0000c0{n}0_{n}", created=C_NOW - n * 60) for n in range(1, 7)]
    late = _card_row("apr_0000dddd_9", created=C_NOW - 3 * 3600,
                     summary="Decide by: " + A.iso(C_NOW - 540) + " · If no answer: x")
    t = _tray(data, agents, chores + [late], now=C_NOW)
    ids = [it["id"] for it in t["items"] if it["type"] == "card"]
    assert ids[0] == "card:apr_0000dddd_9" and len(ids) == A.CARD_TRAY_MAX
    assert next(it for it in t["items"] if it["type"] == "card_fold")["card_fold"] == {"total": 2}


def test_the_card_rule_reuses_its_evidence_and_reads_a_few_stale_seats_per_build(data):
    """LOW-MEDIUM cost: a real read reuses a seat's evidence younger than CARD_CHAT_FRESH_S and reads at most
    CARD_READS_PER_BUILD seats, the never-read then the stalest first."""
    seats = [f"s{n}" for n in range(6)]
    agents = [{"id": s, "state": "working"} for s in seats]
    cards = [_card_row(f"apr_00{n}0ffff_{n}", agent=s, created=C_NOW - 600 - n) for n, s in enumerate(seats)]
    fn = _chat({})
    per = A.CARD_READS_PER_BUILD
    _tray(data, agents, cards, now=C_NOW, replies_fn=fn)
    assert len(fn.calls) < len(seats)                                 # never one read per seat in one build
    assert [a for a, _ in fn.calls] == seats[:per]                   # the newest cards' seats first
    _tray(data, agents, cards, now=C_NOW + 30, replies_fn=fn)
    assert [a for a, _ in fn.calls[per:]] == seats[per:]             # then the seats never read, nothing else
    n = len(fn.calls)
    for k in range(5):                                                # inside CARD_CHAT_FRESH_S: no read at all
        _tray(data, agents, cards, now=C_NOW + 60 + k * 30, replies_fn=fn)
    assert len(fn.calls) == n
    _tray(data, agents, cards, now=C_NOW + A.CARD_CHAT_FRESH_S + 1, replies_fn=fn)
    assert [a for a, _ in fn.calls[n:]] == seats[:per]               # stale again: the oldest reads, no more


def test_the_fold_number_is_in_the_fingerprint_but_off_the_count(data):
    """LOW: a change of "Cards waiting (N)" changes the fingerprint (clients refetch) and never the badge count."""
    agents = [{"id": "dev", "state": "working"}]
    base = [_stuck_row("apr_s1")] + [_card_row(f"apr_w{n}") for n in range(2)]
    a = A.fingerprint(_tray(data, agents, base, now=C_NOW))
    b = A.fingerprint(_tray(data, agents, base + [_card_row("apr_w9")], now=C_NOW))
    assert (a["top_id"], a["count"]) == (b["top_id"], b["count"]) == ("card:apr_s1", 1)
    assert (a["card_fold"], b["card_fold"]) == (2, 3) and a != b


def test_a_promise_card_with_obligation_ids_is_never_a_card_item(data):
    """v1.4: the call's obligations show instead (step 2); a promise card with no known ids stays a normal card."""
    now = A.epoch("2026-12-31T19:00:00Z")
    soon = "Decide by: 2026-12-31T20:00:00Z · If no answer: it stays on your list"
    folded = _card_row("apr_p1", kind="human_task", feature="post_call_promises", summary=soon, blocks="Ana",
                       evidence={"obligations": ["obl_1", "obl_2"], "call_id": "c1"})
    bare = _card_row("apr_p2", kind="human_task", feature="post_call_promises", summary=soon, blocks="Ana",
                     evidence={"obligations": [], "call_id": "c2"})
    assert _ids(_tray(data, [], [folded, bare], now=now)) == ["card:apr_p2"]
    assert A.promise_card_folded(folded) and not A.promise_card_folded(bare)
    assert not A.promise_card_folded(dict(folded, feature="commitment"))


@pytest.mark.parametrize("text,want", [
    ("Decide by: Wed 31 Dec 15:00 ZT · If no answer: x", "2026-12-31T20:00:00Z"),
    ("Decide by: Wed Dec 31, 3:00 PM ZT · If no answer: x", "2026-12-31T20:00:00Z"),
    ("Decide by: 2026-12-31T20:00:00Z · If no answer: x", "2026-12-31T20:00:00Z"),
    ("Decide by: Thu 01 Jan 09:30 ZT · If no answer: x", "2027-01-01T14:30:00Z"),    # the nearest year
    ("Decide by: end of the week · If no answer: x", None),
    ("Ship it? · Decide by: Wed 31 Dec 15:00", None),                                    # not the first line's head
])
def test_decide_by_reads_the_fleet_shapes_in_his_zone(text, want):
    got = A.decide_by(text, A.epoch("2026-12-31T17:00:00Z"), "Etc/GMT+5")
    assert (None if got is None else A.iso(got)) == want


def _replies_fn(rows):
    return lambda agent, start: {"ok": True, "replies": rows, "count": len(rows), "partial": False}


def test_a_seat_working_on_his_ask_is_in_motion_with_its_latest_progress_line(data):
    _person_ask(data, NOW - 360)
    rows = [{"ts": _iso(NOW - 300), "text": "On it.\n\n⤷ continuing", "turn": 7, "opener": "person"},
            {"ts": _iso(NOW - 60), "text": "alarm digest sent", "turn": 8, "opener": "agent"}]       # a mail turn
    t = _tray(data, [{"id": "dev", "state": "working", "activity": "Active turn (Bash)"}], replies_fn=_replies_fn(rows))
    [it] = t["items"]
    assert it["id"] == f"in_motion:dev@{int(NOW - 360)}" and it["type"] == "in_motion" and it["section"] == "now"
    assert it["progress"]["state"] == "working" and it["progress"]["line"] == "On it."
    assert it["why"] == "working on your ask · 6 min" and it["agent"] == "dev"
    # an idle seat, or a seat that answered him, is not in motion
    assert _tray(data, [{"id": "dev", "state": "idle"}], replies_fn=_replies_fn(rows))["items"] == []
    done = rows + [{"ts": _iso(NOW - 30), "text": "Tray built: 3 routes", "turn": 7, "opener": "person"}]
    assert _tray(data, [{"id": "dev", "state": "working"}], replies_fn=_replies_fn(done))["items"] == []


def test_unreadable_replies_still_show_a_working_seat_in_motion(data):
    _person_ask(data, NOW - 360)
    [it] = _tray(data, [{"id": "dev", "state": "working", "activity": "Active turn (Bash)"}],
                 replies_fn=lambda a, s: None)["items"]
    assert it["progress"]["line"] == "Active turn (Bash)"


def test_the_answer_to_his_ask_that_landed_while_away_is_an_away_item(data):
    _person_ask(data, NOW - 4 * 3600)
    A.record_look(data, "close", now=NOW - 3 * 3600, min_away=AWAY)
    rows = [{"ts": _iso(NOW - 3500), "text": "**Rental options**: 3 found under 12k", "turn": 3, "opener": "person"}]
    t = _tray(data, [{"id": "dev", "state": "idle"}], replies_fn=_replies_fn(rows))
    [it] = t["items"]
    assert it["id"] == f"away:reply:dev@{int(NOW - 3500)}" and it["title"] == "Rental options: 3 found under 12k"
    assert it["why"].startswith("answer to your ask · ") and it["score_parts"]["boosts"] == 15 and it["new"]



def test_a_reply_row_names_the_owner_in_the_second_person(data, monkeypatch):
    """Away reply rows and the in-motion line carry a seat's own words: they read "your"/"you", never the owner's name,
    as the contract items do (accountability.wording, OWNER_NAMES; gm msg_7b044c74)."""
    monkeypatch.setenv("OWNER_NAMES", "Pat Owner,Pat")
    _person_ask(data, NOW - 4 * 3600)
    A.record_look(data, "close", now=NOW - 3 * 3600, min_away=AWAY)
    rows = [{"ts": _iso(NOW - 3500), "text": "Pat's invoice is sent; Pat can check it", "turn": 3, "opener": "person"}]
    [it] = _tray(data, [{"id": "dev", "state": "idle"}], replies_fn=_replies_fn(rows))["items"]
    assert it["title"] == "Your invoice is sent; you can check it"
    monkeypatch.delenv("OWNER_NAMES")
    [it] = _tray(data, [{"id": "dev", "state": "idle"}], replies_fn=_replies_fn(rows))["items"]
    assert it["title"] == "Pat's invoice is sent; Pat can check it"      # no OWNER_NAMES: unchanged


def test_done_task_and_message_rows_name_the_owner_in_the_second_person(data, monkeypatch):
    """A done task's title and a seat's message subject are seat words too (review r1 M). The secret fallback is kept."""
    monkeypatch.setenv("OWNER_NAMES", "Pat Owner,Pat")
    A.record_look(data, "close", now=NOW - 3 * 3600, min_away=AWAY)
    _done_task(data, "t1", NOW - 3600, title="send Pat's invoice")
    con = sqlite3.connect(data / "state" / "tasks.db")
    con.execute("INSERT INTO messages VALUES ('m1','dev-g3','operator','Pat can review the draft',?)", (_iso(NOW - 1800),))
    con.commit(); con.close()
    titles = {i["id"]: i["title"] for i in _tray(data)["items"]}
    assert titles["away:task:t1"] == "Done: send your invoice"
    assert titles["away:msg:m1"] == "dev: You can review the draft"


def test_the_in_motion_line_names_the_owner_in_the_second_person(data, monkeypatch):
    monkeypatch.setenv("OWNER_NAMES", "Pat Owner,Pat")
    _person_ask(data, NOW - 360)
    [it] = _tray(data, [{"id": "dev", "state": "working", "activity": "Drafting Pat's reply"}],
                 replies_fn=lambda a, s: None)["items"]
    assert it["progress"]["line"] == "Drafting your reply"


# -- ordering --

def _it(iid, score, *, type_=None, person=None, rule=None, section="now", agent=None):
    type_ = type_ or iid.split(":", 1)[0]
    it = A._item(type_, iid.split(":", 1)[1], title=iid, why="", stakes=score, urgency=0, rule=rule,
                 section=section, agent=agent,
                 person=None if person is None else {"id": person, "name": person.title(), "relationship": "client"})
    return it


def test_never_more_than_two_of_one_type_in_a_row(data):
    items = [_it("card:a", 90), _it("card:b", 80), _it("card:c", 70), _it("card:d", 60), _it("in_motion:x", 10)]
    assert [i["id"] for i in A.rank(items, NOW)] == ["card:a", "card:b", "in_motion:x", "card:c", "card:d"]


def test_a_third_row_for_one_person_folds_into_person_more_at_that_rank(data):
    items = [_it("obligation:a", 90, person="ana"), _it("obligation:b", 80, person="ana"),
             _it("card:z", 75), _it("obligation:c", 70, person="ana"), _it("in_motion:y", 65),
             _it("obligation:d", 60, person="ana")]
    out = A.rank(items, NOW)
    assert [i["id"] for i in out] == ["obligation:a", "obligation:b", "card:z", "person_more:ana", "in_motion:y"]
    fold = out[3]
    assert fold["title"] == "Ana: +2 more" and fold["more"] == {"total": 2, "item_ids": ["obligation:c", "obligation:d"]}
    assert fold["score"] == 70 and fold["person"] == {"id": "ana", "name": "Ana", "relationship": "client"}
    assert fold["actions"][0]["path"] == "/away/tray/person/ana"


def test_a_hard_rule_item_is_never_folded_even_as_a_persons_third(data):
    items = [_it("obligation:a", 90, person="ana"), _it("obligation:b", 80, person="ana"),
             _it("meeting:m", 70, person="ana", rule="meeting_2h"), _it("obligation:c", 60, person="ana"),
             _it("obligation:d", 50, person="ana", rule="money_legal")]
    out = [i["id"] for i in A.rank(items, NOW)]
    assert "meeting:m" in out and "obligation:d" in out and "person_more:ana" in out and "obligation:c" not in out


def test_the_backlog_is_always_last_lowest_and_counted_only_alone(data):
    backlog = _it("backlog:obligations", 99, rule="money_legal")
    out = A.rank([backlog, _it("card:a", 10)], NOW)
    assert [i["id"] for i in out] == ["card:a", "backlog:obligations"]
    assert out[-1]["score"] == 0 and out[-1]["score_parts"]["rule"] is None
    t = _tray(data, [{"id": "dev", "state": "idle"}], [_stuck_row("apr_a")], extra_items=[_it("backlog:obligations", 5)])
    assert _ids(t) == ["card:apr_a", "backlog:obligations"] and t["count"] == 1
    t = _tray(data, extra_items=[_it("backlog:obligations", 5)])
    assert t["count"] == 1 and t["state_hint"] == "small"


def test_person_more_counts_as_one_and_acting_on_a_folded_row_drops_n(data):
    extra = [_it(f"obligation:{k}", 90 - n, person="ana") for n, k in enumerate("abcd")]
    t = _tray(data, extra_items=[dict(e) for e in extra])
    assert t["count"] == 3 and t["items"][2]["more"]["total"] == 2
    A.record_act(data, "obligation:c", "done", now=NOW)
    t = _tray(data, extra_items=[dict(e) for e in extra])
    assert t["items"][2]["more"] == {"total": 1, "item_ids": ["obligation:d"]} and t["count"] == 3   # N drops by one
    assert t["items"][2]["title"] == "Ana: +1 more"
    assert [i["id"] for i in A.person_items(data, [], [], "ana", scan=no_secrets, now=NOW, min_away=AWAY,
                                            extra_items=[dict(e) for e in extra])] == \
        ["obligation:a", "obligation:b", "obligation:d"]


def test_the_away_section_stays_on_top(data):
    items = [_it("card:a", 95), _it("away:x", 40, section="away"), _it("away:y", 30, section="away"),
             _it("away:z", 20, section="away")]
    assert [i["id"] for i in A.rank(items, NOW)] == ["away:x", "away:y", "away:z", "card:a"]


def test_an_agent_scope_keeps_its_items_and_the_urgent_global_ones(data):
    extra = [_it("card:mine", 50, agent="dev"), _it("card:theirs", 60, agent="other"),
             _it("meeting:m", 40, rule="meeting_2h"), _it("obligation:o", 30, rule="money_legal"),
             _it("obligation:p", 90)]
    t = _tray(data, extra_items=extra, agent="dev-g7")
    assert t["scope"] == {"agent": "dev"} and sorted(_ids(t)) == ["card:mine", "meeting:m", "obligation:o"]
    assert _tray(data, extra_items=[dict(e) for e in extra])["scope"] == {"agent": None}


def test_the_fingerprint_is_the_top_and_the_count(data):
    t = _tray(data, [{"id": "dev", "state": "idle"}], [_stuck_row("apr_a")])
    assert A.fingerprint(t) == {"version": 1, "top_id": "card:apr_a", "count": 1, "card_fold": 0}
    assert A.fingerprint(_tray(data)) == {"version": 1, "top_id": None, "count": 0, "card_fold": 0}


def test_every_served_item_has_the_contract_fields_and_nothing_private(data):
    A.record_look(data, "close", now=NOW - 3 * 3600, min_away=AWAY)
    _done_task(data, "t1", NOW - 3600)
    t = _tray(data, [{"id": "dev", "state": "idle"}], [_stuck_row("apr_a")])
    want = {"id", "type", "section", "title", "why", "score", "score_parts", "due_at", "due_source", "person",
            "company", "agent", "progress", "refs", "link", "actions", "new"}
    for it in t["items"]:
        assert set(it) == want, it
        assert set(it["score_parts"]) == {"stakes", "urgency", "boosts", "rule"} and 0 <= it["score"] <= 100
    assert set(t) == {"version", "now", "last_look", "returning", "return", "state_hint", "count", "scope", "items"}


# ---- round 2 (review #1019 r1, gm msg_c66596c5) -------------------------------------------------------------------

def test_a_return_a_look_opened_is_replaced_by_the_next_absence(data):
    """r1 #1 (HIGH): a look that opens the return stamps opened_at == last_look; the next absence must still replace it."""
    A.record_look(data, "close", now=NOW - 3 * 3600, min_away=AWAY)
    A.record_look(data, "foreground", now=NOW, min_away=AWAY)              # look first: this look opens the return
    first = _tray(data, now=NOW + 1)["return"]
    assert first["since"] == _iso(NOW - 3 * 3600)
    later = NOW + 2 * 3600                                                  # he left again without send, chat or close
    t = _tray(data, now=later)
    assert t["returning"] and t["return"]["id"] != first["id"] and t["return"]["since"] == _iso(NOW)


def test_a_snoozed_person_more_hides_the_fold_and_its_rows_stay_folded(data):
    extra = lambda: [_it(f"obligation:{k}", 90 - n, person="ana") for n, k in enumerate("abcd")]   # noqa: E731
    assert "person_more:ana" in _ids(_tray(data, extra_items=extra()))
    A.record_act(data, "person_more:ana", "snooze", until="1h", now=NOW)
    t = _tray(data, extra_items=extra(), now=NOW + 60)
    assert _ids(t) == ["obligation:a", "obligation:b"] and t["count"] == 2
    assert "person_more:ana" in _ids(_tray(data, extra_items=extra(), now=NOW + 3601))


def test_a_fold_anchored_in_the_away_section_stays_there_at_its_rank(data):
    items = [_it("away:a", 90, person="ana", section="away"), _it("away:b", 80, person="ana", section="away"),
             _it("away:c", 70, person="ana", section="away"), _it("away:d", 60, section="away"), _it("card:z", 99)]
    out = A.rank(items, NOW)
    assert [(i["id"], i["section"]) for i in out] == [("away:a", "away"), ("away:b", "away"),
                                                      ("person_more:ana", "away"), ("away:d", "away"), ("card:z", "now")]


def test_an_act_on_an_item_that_left_the_tray_is_gone_and_stores_nothing(data):
    """r2 #1: a well-formed id no longer in the tray (answered elsewhere, a closed return) is a no-op, never an error;
    register rows and step 2's meetings are always taken; a malformed id or unknown type is UnknownItem (404)."""
    present = {"card:apr_1"}
    assert A.record_act(data, "card:apr_2", "dismiss", now=NOW, present=present) == {"item_id": "card:apr_2",
                                                                                     "state": "gone"}
    assert not (data / "state" / "away-tray-acts.json").exists()
    assert A.record_act(data, "card:apr_1", "dismiss", now=NOW, present=present)["state"] == "dismissed"
    assert A.record_act(data, "obligation:obl_1", "done", now=NOW, present=present)["state"] == "done"
    assert A.record_act(data, "meeting:evt_9", "snooze", until="1h", now=NOW, present=present)["state"] == "snoozed"
    for bad in ("nope", "widget:x", "card:../x"):
        with pytest.raises(A.UnknownItem):
            A.record_act(data, bad, "dismiss", now=NOW, present=present)


def test_old_acts_are_pruned_but_never_while_their_item_is_present(data):
    A.record_act(data, "card:old_gone", "dismiss", now=NOW)
    A.record_act(data, "card:old_here", "dismiss", now=NOW)
    later = NOW + A.ACTS_KEEP_S + 10
    A.record_act(data, "card:new", "dismiss", now=later, present={"card:old_here", "card:new"})
    acts = json.loads((data / "state" / "away-tray-acts.json").read_text())
    assert sorted(acts) == ["card:new", "card:old_here"]
    # a card dismissed 60+ days ago and still pending stays hidden
    assert _ids(_tray(data, [{"id": "dev", "state": "idle"}], [_stuck_row("old_here")], now=later)) == []


def test_the_act_map_is_capped_oldest_gone_first(data, monkeypatch):
    monkeypatch.setattr(A, "ACTS_MAX", 3)
    for n in range(5):
        A.record_act(data, f"card:c{n}", "dismiss", now=NOW + n, present={"card:c0"} | {f"card:c{n}"})
    acts = json.loads((data / "state" / "away-tray-acts.json").read_text())
    assert sorted(acts) == ["card:c0", "card:c3", "card:c4"]              # c0 is present: kept past the cap


def test_the_act_log_rotates_at_its_size_cap(data, monkeypatch):
    monkeypatch.setattr(A, "ACT_LOG_MAX_BYTES", 200)
    for n in range(6):
        A.record_act(data, f"card:c{n}", "dismiss", now=NOW)
    log = data / "state" / "away-tray-acts.jsonl"
    assert (data / "state" / "away-tray-acts.jsonl.1").exists() and log.stat().st_size < 400


def test_a_failed_write_leaves_no_temp_file_and_the_old_file_intact(data, monkeypatch):
    A.record_look(data, "foreground", now=NOW, min_away=AWAY)
    before = (data / "state" / "away-look.json").read_text()

    def bad_dump(*a, **k):
        raise TypeError("cannot encode")
    monkeypatch.setattr(A.json, "dump", bad_dump)
    with pytest.raises(TypeError):
        A.record_look(data, "foreground", now=NOW + 5, min_away=AWAY)
    monkeypatch.undo()
    assert (data / "state" / "away-look.json").read_text() == before
    assert not list((data / "state").glob("*.tmp"))


# -- down seats (gm msg_c66596c5) --

LEFT = NOW - 3 * 3600


def _away_since_left(d):
    A.record_look(d, "close", now=LEFT, min_away=AWAY)


def _episode(d, seat, start, end=None):
    p = d / "state" / "away-down.json"
    eps = json.loads(p.read_text())["episodes"] if p.exists() else []
    eps.append({"seat": seat, "since": _iso(start), "until": None if end is None else _iso(end)})
    p.write_text(json.dumps({"episodes": eps}))


def _down_ids(t):
    return [i["id"] for i in t["items"] if i["id"].startswith("away:down:")]


def test_each_sweep_opens_and_closes_a_down_episode(data):
    A.note_down(data, [{"id": "dev", "state": "crashed"}, {"id": "ok", "state": "working"}], now=NOW)
    A.note_down(data, [{"id": "dev", "state": "crashed"}], now=NOW + 60)   # still down: the same episode
    eps = A.note_down(data, [{"id": "dev", "state": "idle"}], now=NOW + 120)
    assert eps == [{"seat": "dev", "since": _iso(NOW), "until": _iso(NOW + 120)}]


def test_a_retired_service_or_parked_seat_never_opens_an_episode(data):
    (data / "registry.json").write_text(json.dumps({"agents": {"old": {"status": "retired"},
                                                                "svc": {"runtime": "service"}}}))
    (data / "state" / "parked").mkdir()
    (data / "state" / "parked" / "napper.json").write_text(json.dumps({"schema": 1, "state": "parked"}))
    rows = [{"id": s, "state": "crashed"} for s in ("old", "svc", "napper")]
    assert A.note_down(data, rows, now=NOW) == []


def test_a_seat_still_down_at_his_return_is_one_failed_item(data):
    _away_since_left(data)
    _episode(data, "dev", NOW - 120)                                        # down 2 min, still down
    t = _tray(data, [{"id": "dev", "state": "crashed"}])
    [it] = t["items"]
    assert it["id"] == f"away:down:dev@{int(NOW - 120)}" and it["title"] == "dev is down" and it["section"] == "away"
    assert it["progress"]["state"] == "failed" and it["why"] == "failed · down 2 min"


def test_a_seat_back_up_within_ten_minutes_is_not_news_longer_is(data):
    _away_since_left(data)
    _episode(data, "blip", NOW - 3600, NOW - 3600 + 300)                    # 5 min
    _episode(data, "long", NOW - 7200, NOW - 7200 + 1200)                   # 20 min
    _episode(data, "before", LEFT - 7200, LEFT - 3600)                      # over before he left
    t = _tray(data, [{"id": s, "state": "working"} for s in ("blip", "long", "before")])
    assert _down_ids(t) == [f"away:down:long@{int(NOW - 7200)}"]
    assert t["items"][0]["title"] == "long went down" and t["items"][0]["why"].startswith("failed · was down 20 min")


def test_three_or_more_seats_in_one_absence_fold_into_one_item(data):
    _away_since_left(data)
    for n, seat in enumerate(("a1", "a2", "a3")):
        _episode(data, seat, NOW - 3000 + n)
    t = _tray(data, [{"id": s, "state": "crashed"} for s in ("a1", "a2", "a3")])
    [it] = t["items"]
    assert it["id"].startswith(f"away:down:{t['return']['id']}:") and it["title"] == "3 agents went down"
    assert [s["agent"] for s in it["down"]["seats"]] == ["a1", "a2", "a3"] and it["why"].endswith("a1, a2, a3")


def test_a_seat_that_rotated_is_never_a_failure(data):
    _away_since_left(data)
    con = sqlite3.connect(data / "state" / "orchestra-registry.db")
    con.execute("CREATE TABLE generations (root TEXT, generation INT, promoted_at TEXT, retired_at TEXT)")
    con.execute("INSERT INTO generations VALUES ('dev', 12, ?, NULL)", (_iso(NOW - 3000 + 400),))
    con.commit(); con.close()
    _episode(data, "dev", NOW - 3000, NOW - 3000 + 1500)                    # down 25 min across its swap
    _episode(data, "other", NOW - 3000, NOW - 3000 + 1500)
    t = _tray(data, [{"id": "dev", "state": "working"}, {"id": "other", "state": "working"}])
    assert _down_ids(t) == [f"away:down:other@{int(NOW - 3000)}"]


def test_a_parked_seat_is_never_a_failure(data):
    _away_since_left(data)
    (data / "state" / "parked").mkdir()
    (data / "state" / "parked" / "dev.json").write_text(json.dumps({"schema": 1, "state": "parking"}))
    _episode(data, "dev", NOW - 120)
    assert _down_ids(_tray(data, [{"id": "dev", "state": "crashed"}])) == []


def test_down_seats_show_only_on_a_return(data):
    A.record_look(data, "foreground", now=NOW - 60, min_away=AWAY)
    _episode(data, "dev", NOW - 120)
    assert _down_ids(_tray(data, [{"id": "dev", "state": "crashed"}])) == []


# -- why-line times (gm msg_c66596c5) --

def test_why_times_are_relative_today_and_a_dated_clock_in_his_zone_otherwise():
    now = A.epoch("2026-12-31T17:00:00Z")                                   # 12:00 in the synthetic UTC-5 zone
    ck = A._Clock(now, "Etc/GMT+5", "ZT")
    assert ck.ago(now - 1500) == "25 min ago" and ck.until(now + 4800) == "in 1 h 20 min"
    assert ck.ago(A.epoch("2026-12-30T19:02:00Z")) == "Wed 30 Dec 14:02 ZT"
    assert ck.until(A.epoch("2027-01-01T14:00:00Z")) == "Fri 01 Jan 09:00 ZT"
    assert ck.since(A.epoch("2026-12-29T15:00:00Z")) == "since Tue 29 Dec 10:00 ZT"
    assert ck.since(now - 7200) == "2 h"


def test_a_decide_by_past_today_names_the_day_and_the_payload_stays_utc(data):
    now = A.epoch("2027-01-01T04:00:00Z")                                   # 23:00 in the synthetic zone
    card = _card_row("apr_d", agent="busy", created=now - 60,
                     summary="Decide by: 2027-01-01T04:30:00Z · If no answer: nothing")   # 23:30 ZT today
    tomorrow = _card_row("apr_t", agent="busy", created=now - 60,
                         summary="Decide by: 2027-01-01T05:30:00Z · If no answer: nothing")   # 00:30 ZT tomorrow
    t = _tray(data, [{"id": "busy", "state": "working"}], [card, tomorrow], now=now, tz="Etc/GMT+5", tz_label="ZT")
    by = {i["id"]: i for i in t["items"]}
    assert by["card:apr_d"]["why"] == "decide by · in 30 min · busy will do it once you answer" and by["card:apr_d"]["due_at"] == "2027-01-01T04:30:00Z"
    assert by["card:apr_t"]["why"] == "decide by · Fri 01 Jan 00:30 ZT · busy will do it once you answer"



# ---- round 3 (review #1019 r2) ------------------------------------------------------------------------------------

def _generation(d, seat, promoted=None, retired=None):
    con = sqlite3.connect(d / "state" / "orchestra-registry.db")
    con.execute("CREATE TABLE IF NOT EXISTS generations (root TEXT, generation INT, promoted_at TEXT, retired_at TEXT)")
    con.execute("INSERT INTO generations VALUES (?, 1, ?, ?)",
                (seat, None if promoted is None else _iso(promoted), None if retired is None else _iso(retired)))
    con.commit(); con.close()


def test_a_failed_swap_still_down_is_a_failure(data):
    _away_since_left(data)
    _generation(data, "dev", retired=NOW - 3000)                           # the old generation retired...
    _episode(data, "dev", NOW - 3000)                                       # ...and the new one never came up
    assert _down_ids(_tray(data, [{"id": "dev", "state": "crashed"}])) == [f"away:down:dev@{int(NOW - 3000)}"]


def test_a_crash_that_ended_in_a_recovery_promotion_is_a_failure(data):
    _away_since_left(data)
    _generation(data, "dev", promoted=NOW - 3000 + 1200)                    # the promotion came 20 min in, ending it
    _episode(data, "dev", NOW - 3000, NOW - 3000 + 1260)                    # short enough to pass the length cap
    t = _tray(data, [{"id": "dev", "state": "working"}])
    assert _down_ids(t) == [f"away:down:dev@{int(NOW - 3000)}"]


def test_a_swap_at_the_start_that_stayed_down_long_is_a_failure(data):
    _away_since_left(data)
    _generation(data, "dev", promoted=NOW - 6000 + 60)
    _episode(data, "dev", NOW - 6000, NOW - 6000 + A.ROTATION_MAX_S + 600)  # back up only after 40 min
    assert _down_ids(_tray(data, [{"id": "dev", "state": "working"}])) == [f"away:down:dev@{int(NOW - 6000)}"]


def test_a_dismissed_down_fold_shows_again_when_another_seat_goes_down(data):
    _away_since_left(data)
    for n, seat in enumerate(("a1", "a2", "a3")):
        _episode(data, seat, NOW - 3000 + n)
    agents = [{"id": s, "state": "crashed"} for s in ("a1", "a2", "a3", "a4")]
    [first] = _down_ids(_tray(data, agents))
    expand = {}
    present = A.item_ids(data, agents, [], scan=no_secrets, now=NOW, min_away=AWAY, expand=expand)
    A.record_act(data, first, "dismiss", now=NOW, present=present, expand=expand)
    assert _down_ids(_tray(data, agents, now=NOW + 1)) == []
    _episode(data, "a4", NOW + 60)                                          # a later failure in the same return
    t = _tray(data, agents, now=NOW + 120)
    # r4: the fold's dismissal sticks to each seat it held; only the new failure shows, on its own
    assert _down_ids(t) == [f"away:down:a4@{int(NOW + 60)}"]


def test_a_sweep_skips_its_down_note_while_the_tray_lock_is_held(data):
    with A._TrayLock(data):
        import threading
        got = []
        th = threading.Thread(target=lambda: got.append(A.note_down(data, [{"id": "dev", "state": "crashed"}],
                                                                  now=NOW, wait=False)))
        th.start(); th.join(5)
        assert not th.is_alive() and got == [None]
    assert not (data / "state" / "away-down.json").exists()
    assert A.note_down(data, [{"id": "dev", "state": "crashed"}], now=NOW, wait=False)[0]["seat"] == "dev"



# ---- round 4 (review #1019 r3) ------------------------------------------------------------------------------------

def test_a_swap_in_progress_is_excused_until_it_passes_thirty_minutes_still_down(data):
    _away_since_left(data)
    _generation(data, "dev", retired=NOW - 300)                             # a swap started 5 min ago
    _episode(data, "dev", NOW - 300)
    agents = [{"id": "dev", "state": "crashed"}]
    assert _down_ids(_tray(data, agents)) == []
    later = NOW - 300 + A.ROTATION_MAX_S + 60                               # 31 min, still down: a failed swap
    assert _down_ids(_tray(data, agents, now=later)) == [f"away:down:dev@{int(NOW - 300)}"]


def test_a_reply_item_whose_replies_are_not_cached_is_taken_not_gone(data):
    _person_ask(data, NOW - 4 * 3600)
    _away_since_left(data)
    agents = [{"id": "dev", "state": "idle"}]
    cold = A.item_ids(data, agents, [], scan=no_secrets, now=NOW, min_away=AWAY, replies_fn=lambda a, s: None)
    iid = f"away:reply:dev@{int(NOW - 3500)}"
    assert A.record_act(data, iid, "dismiss", now=NOW, present=cold)["state"] == "dismissed"
    known = A.item_ids(data, agents, [], scan=no_secrets, now=NOW, min_away=AWAY, replies_fn=_replies_fn([]))
    assert A.record_act(data, f"away:reply:dev@{int(NOW - 100)}", "dismiss", now=NOW, present=known)["state"] == "gone"


def test_dismissed_singles_stay_hidden_when_a_third_seat_goes_down(data):
    _away_since_left(data)
    agents = [{"id": s, "state": "crashed"} for s in ("a1", "a2", "a3")]
    _episode(data, "a1", NOW - 3000)
    _episode(data, "a2", NOW - 2900)
    for iid in _down_ids(_tray(data, agents)):
        A.record_act(data, iid, "dismiss", now=NOW)
    _episode(data, "a3", NOW - 60)
    assert _down_ids(_tray(data, agents, now=NOW + 10)) == [f"away:down:a3@{int(NOW - 60)}"]


def test_a_fold_that_loses_a_seat_after_its_dismissal_stays_dismissed(data):
    _away_since_left(data)
    agents = [{"id": s, "state": "crashed"} for s in ("a1", "a2", "a3", "a4")]
    for n, seat in enumerate(("a1", "a2", "a3", "a4")):
        _episode(data, seat, NOW - 3000 + n)
    [fold] = _down_ids(_tray(data, agents))
    expand = {}
    present = A.item_ids(data, agents, [], scan=no_secrets, now=NOW, min_away=AWAY, expand=expand)
    A.record_act(data, fold, "dismiss", now=NOW, present=present, expand=expand)
    p = data / "state" / "away-down.json"                                   # a4 turns out to be a quick blip
    eps = json.loads(p.read_text())["episodes"]
    eps[-1]["until"] = _iso(NOW - 3000 + 3 + 60)
    p.write_text(json.dumps({"episodes": eps}))
    assert _down_ids(_tray(data, agents[:3], now=NOW + 10)) == []


# -- review #1023 r2 (residual findings) --

def test_two_overlapping_builds_read_each_stale_seat_once(data):
    """A seat is marked in flight, under the lock, before its read: a build that starts while another is reading picks
    the OTHER stale seats (web, phone and watch refetch on one tray event)."""
    seats = [f"s{n}" for n in range(6)]
    agents = [{"id": s, "state": "working"} for s in seats]
    cards = [_card_row(f"apr_00{n}0eeee_{n}", agent=s, created=C_NOW - 600 - n) for n, s in enumerate(seats)]
    calls, inner = [], []

    def fn(agent, start):
        calls.append(agent)
        if not inner:                           # the second build runs while the first is inside its first read
            inner.append(True)
            _tray(data, agents, cards, now=C_NOW, replies_fn=fn)
        return {"ok": True, "replies": [], "count": 0, "partial": False}
    _tray(data, agents, cards, now=C_NOW, replies_fn=fn)
    assert sorted(calls) == seats and len(calls) == len(set(calls))
    assert A._card_inflight == {}                                     # every mark released


def test_an_older_read_finishing_last_never_replaces_a_newer_last_turn(data):
    """Read stamps order the reads by start: a read that started first but returned last merges its mentions and
    keeps the newer read's last turn (here: the seat moved on, so its card is no longer waiting_seat)."""
    agents = [{"id": "dev", "state": "idle"}]
    cards = [_card_row("apr_7a7b7c7d_1", created=C_NOW - 600)]
    late = C_NOW + A.CARD_INFLIGHT_MAX_S + 1                          # the first read's mark is taken as lost by then
    newer = []

    def slow(agent, start):                     # the first read: the newer build runs and writes before it returns
        if not newer:
            newer.append(_tray(data, agents, cards, now=late, replies_fn=lambda a, s: {
                "ok": True, "count": 1, "partial": False,
                "replies": [{"ts": A.iso(late - 5), "text": "Moved on to the docs.", "turn": 9, "opener": "agent"}]}))
        return {"ok": True, "count": 1, "partial": False,
                "replies": [{"ts": A.iso(C_NOW - 30), "text": "Filed apr_7a7b7c7d; waiting.", "turn": 8,
                             "opener": "agent"}]}
    _tray(data, agents, cards, now=C_NOW, replies_fn=slow)
    assert _rules(newer[0]) == {}
    peek = _tray(data, agents, cards, now=late + 1, replies_fn=lambda a, s: None, write=False, card_reads=False)
    assert _rules(peek) == {}                                         # the older read did not bring its last turn back
    ev = A._card_chat[A._chat_key(data, "dev")]
    assert ev["last"] == frozenset() and ev["at"] == late


def test_a_seat_whose_read_fails_backs_off_and_never_crowds_out_the_others(data):
    """A failed read is not retried for CARD_READ_RETRY_S, so seats whose reads keep timing out cannot take every
    read of every build; the readable stale seats get them."""
    bad = [f"f{n}" for n in range(A.CARD_READS_PER_BUILD)]
    good = ["r0", "r1"]
    agents = [{"id": s, "state": "working"} for s in bad + good]
    cards = [_card_row(f"apr_0{n}0{n}dddd_{n}", agent=s, created=C_NOW - 600 - n)
             for n, s in enumerate(bad + good)]                       # the failing seats have the newest cards
    calls = []

    def fn(agent, start):
        calls.append(agent)
        return None if agent in bad else {"ok": True, "replies": [], "count": 0, "partial": False}
    _tray(data, agents, cards, now=C_NOW, replies_fn=fn)
    assert calls == bad
    _tray(data, agents, cards, now=C_NOW + 10, replies_fn=fn)        # inside the backoff: the readable seats read
    assert calls[len(bad):] == good
    n = len(calls)
    _tray(data, agents, cards, now=C_NOW + 20, replies_fn=fn)        # nothing stale, nothing past its backoff
    assert len(calls) == n
    _tray(data, agents, cards, now=C_NOW + A.CARD_READ_RETRY_S, replies_fn=fn)
    assert calls[n:] == bad                                           # the backoff over: tried again


def test_the_fingerprint_reads_the_contract_field_card_fold_total():
    fold = {"id": A.CARD_FOLD_ID, "type": "card_fold", "card_fold": {"total": 7}}
    assert A.fingerprint({"items": [fold], "count": 1})["card_fold"] == 7


def test_a_chore_the_agent_named_to_him_ranks_as_told_you_for_the_cap(data):
    """review r2 (ranking): a chore that is also told_you scores like one (urgency 20) and takes a told_you cap rank,
    not the chores' last rank, so a waiting_seat card (50) never keeps a place over it (55)."""
    agents = [{"id": "dev", "state": "idle"}]
    chore = _stuck_row("apr_c0c0c0c0_1", created=C_NOW - 68 * 86400)
    waiting = [_card_row(f"apr_d000000{n}_{n}", created=C_NOW - n * 30) for n in range(1, 6)]
    rows = [_reply("apr_c0c0c0c0 is on your phone.", 600, turn=1),
            _reply("Posted " + " ".join(f"apr_d000000{n}" for n in range(1, 6)) + ", waiting.", 60, turn=2,
                   opener="agent")]
    t = _tray(data, agents, [chore] + waiting, now=C_NOW, replies_fn=_chat(rows))
    got = {it["id"]: it for it in t["items"] if it["type"] == "card"}
    assert "card:apr_c0c0c0c0_1" in got and got["card:apr_c0c0c0c0_1"]["score"] == 55, got.keys()
    assert len(got) == A.CARD_TRAY_MAX
