"""pipeline_status: is one of the owner's pipelines running right now, answered in one sentence, on SYNTHETIC files.

Found on a call (12-04): "are we still running intake on WhatsApp messages?" got knowledge (dated facts), list_agents
(17 s, 912 lines) and a roadmap lookup, and no answer before the call ended. A status question needs one fast read of
the live state: the store's newest row, the last pull, the Mac."""
import json
import os
import sqlite3
import time
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import pytest

from services.arturo import pipeline_status as ps

TZ = ZoneInfo("America/Bogota")                                   # UTC-5, no DST
NOW = int(datetime(2026, 12, 4, 19, 50, tzinfo=timezone.utc).timestamp())       # 14:50 local


def _store(tmp_path):
    p = tmp_path / "intake-store.db"
    c = sqlite3.connect(p)
    c.execute("CREATE TABLE items (id TEXT PRIMARY KEY, source TEXT NOT NULL, thread TEXT, sender TEXT, from_me INTEGER,"
              " ts INTEGER, text TEXT, url TEXT, meta TEXT, source_id TEXT, summary TEXT, due TEXT, ingested_at INTEGER)")
    rows = [(f"whatsapp:{i}", "whatsapp", NOW - 600 - i * 900) for i in range(7)]              # newest 14:40
    rows += [(f"imessage:{i}", "imessage", NOW - 5 * 3600 - i * 60) for i in range(3)]          # newest 09:50
    c.executemany("INSERT INTO items (id, source, ts) VALUES (?,?,?)", rows)
    c.commit()
    c.close()
    return str(p)


def _log(path, lines, mtime):
    path.write_text("\n".join(lines) + "\n")
    os.utime(path, (mtime, mtime))
    return str(path)


def _cfg(tmp_path, wa_rc=0, wa_age=41 * 60, sweep_age=120, cal_age=20 * 60):
    tmp_path.mkdir(parents=True, exist_ok=True)
    wa_ts = datetime.fromtimestamp(NOW - wa_age, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    cal = tmp_path / "calendar"
    cal.mkdir()
    (cal / "events.json").write_text("{}")
    os.utime(cal / "events.json", (NOW - cal_age, NOW - cal_age))
    return {
        "mac_host": "owner-mac",
        "pull_logs": {
            "whatsapp": _log(tmp_path / "wa.log", ["2026-12-04T17:09:08Z rc=0 items after=3485",
                                                   f"{wa_ts} rc={wa_rc} items after=3492"], NOW - wa_age),
            "imessage": _log(tmp_path / "cont.log", ["continuous[live] pulled 4 (imessage 1 whatsapp 3) | "
                                                     "ingest-lag imessage 2191s whatsapp 2680s",
                                                     'people {"created": 0, "updated": 4}'], NOW - 300),
        },
        "postcall_log": _log(tmp_path / "sweep.log",
                             [json.dumps({"calendar": "fresh", "errors": [], "failed_effects": [{"effect_id": "x"}]})],
                             NOW - sweep_age),
        "calendar_dir": str(cal),
        "expect_every_s": {"whatsapp": 3600, "imessage": 900, "postcall": 300, "calendar": 3600},
    }


def _tailscale(online=True):
    peers = {"k1": {"HostName": "owner-mac", "TailscaleIPs": ["100.1.1.1"], "Online": online},
             "k2": {"HostName": "someone-else", "TailscaleIPs": ["100.2.2.2"], "Online": True}}
    return lambda: json.dumps({"Peer": peers})


def test_whatsapp_intake_in_one_sentence(tmp_path):
    out = ps.status("whatsapp", cfg=_cfg(tmp_path), store=_store(tmp_path), tz=TZ, now=NOW, tailscale=_tailscale())
    first = out.splitlines()[0]
    assert first.startswith("WhatsApp intake is running:"), out
    assert "last pull 2:09 PM (ok)" in first and "newest message 2:40 PM" in first and "Mac online" in first
    assert "7 in the last 3 hours" in first


def test_a_pull_that_stopped_is_said_plainly(tmp_path):
    out = ps.status("whatsapp", cfg=_cfg(tmp_path, wa_age=5 * 3600), store=_store(tmp_path), tz=TZ, now=NOW,
                    tailscale=_tailscale(online=False))
    assert out.startswith("WhatsApp intake looks stalled:"), out
    assert "last pull 9:50 AM, 5 h ago" in out and "Mac offline" in out


def test_a_failed_pull_is_not_running(tmp_path):
    out = ps.status("whatsapp", cfg=_cfg(tmp_path, wa_rc=2), store=_store(tmp_path), tz=TZ, now=NOW,
                    tailscale=_tailscale())
    assert out.startswith("WhatsApp intake looks stalled:") and "failed (rc 2)" in out, out


def test_imessage_intake_reads_its_own_pull(tmp_path):
    out = ps.status("imessage", cfg=_cfg(tmp_path), store=_store(tmp_path), tz=TZ, now=NOW, tailscale=_tailscale())
    assert out.startswith("iMessage intake is running:"), out
    assert "last pull 2:45 PM" in out and "no new iMessages since 9:50 AM" in out


# ---- message age is not lag (call 12-13: "46 minutes, what's causing that lag") -------------------------------------
# The pull log's "ingest-lag imessage 2760s" was the AGE of the newest iMessage (a 2:49 PM tapback re-pulled and
# deduped every minute), growing 60 s a cycle with nobody texting. Arturo read "lag 46 min" as a fault and escalated.
TODAY = int(datetime(2026, 12, 13, 20, 35, tzinfo=timezone.utc).timestamp())    # 3:35 PM local
QUIET = TODAY - 46 * 60                                                          # 2:49 PM, the newest iMessage


def _today(tmp_path, landed_after_s=69, newest=QUIET):
    tmp_path.mkdir(parents=True, exist_ok=True)
    p = tmp_path / "intake-store.db"
    c = sqlite3.connect(p)
    c.execute("CREATE TABLE items (id TEXT PRIMARY KEY, source TEXT NOT NULL, thread TEXT, sender TEXT, from_me INTEGER,"
              " ts INTEGER, text TEXT, url TEXT, meta TEXT, source_id TEXT, summary TEXT, due TEXT, ingested_at INTEGER)")
    c.executemany("INSERT INTO items (id, source, from_me, ts, ingested_at) VALUES (?,?,?,?,?)",
                  [("imessage:old", "imessage", 0, newest - 3000, newest - 3000 + 40),     # landed > 1 h ago: not counted
                   ("imessage:mine", "imessage", 1, newest - 100, TODAY - 120),            # the owner's own: not counted
                   ("imessage:new", "imessage", 0, newest, newest + landed_after_s)])
    c.commit()
    c.close()
    cfg = {"mac_host": "owner-mac",
           "pull_logs": {"imessage": _log(tmp_path / "cont.log",
                                          ["continuous[live] pulled 1 (imessage 1) kept 1 stored 0 | "
                                           f"ingest-lag imessage {TODAY - newest}s | classified 1"], TODAY - 60)},
           "expect_every_s": {"imessage": 900}}
    return cfg, str(p)


def test_todays_shape_says_no_new_messages_since_never_lag(tmp_path):
    cfg, store = _today(tmp_path)
    out = ps.status("imessage", cfg=cfg, store=store, tz=TZ, now=TODAY, tailscale=_tailscale())
    assert out.startswith("iMessage intake is running:"), out
    assert "no new iMessages since 2:49 PM, 46 min ago" in out and "Mac online" in out, out
    assert "lag" not in out.lower(), out                          # 46 min of quiet is not a delay
    assert "messages arrive within ~1 min" in out, out           # the true delay: ingested_at minus ts, last hour


def test_a_real_ingest_delay_is_said_as_a_delay(tmp_path):
    cfg, store = _today(tmp_path, landed_after_s=40 * 60, newest=TODAY - 41 * 60)
    out = ps.status("imessage", cfg=cfg, store=store, tz=TZ, now=TODAY, tailscale=_tailscale())
    assert "messages arrive within ~40 min" in out, out


def test_the_delay_is_the_median_and_names_a_slow_straggler(tmp_path):
    cfg, store = _today(tmp_path, newest=TODAY - 10 * 60)
    c = sqlite3.connect(store)
    c.executemany("INSERT INTO items (id, source, from_me, ts, ingested_at) VALUES (?,?,?,?,?)",
                  [("imessage:a", "imessage", 0, TODAY - 1500, TODAY - 1440),
                   ("imessage:b", "imessage", 0, TODAY - 2400, TODAY - 600)])           # one landed 30 min late
    c.commit()
    c.close()
    out = ps.status("imessage", cfg=cfg, store=store, tz=TZ, now=TODAY, tailscale=_tailscale())
    assert "messages arrive within ~1 min (slowest 30 min)" in out, out


def test_a_history_backfill_is_not_a_delay(tmp_path):
    # live store 12-13: one pull stored dozens of WhatsApp rows sent 3-13 h earlier; the median said "~299 min"
    cfg, store = _today(tmp_path, newest=TODAY - 10 * 60)
    c = sqlite3.connect(store)
    c.executemany("INSERT INTO items (id, source, from_me, ts, ingested_at) VALUES (?,?,?,?,?)",
                  [(f"imessage:bf{i}", "imessage", 0, TODAY - 13 * 3600 + i * 60, TODAY - 300) for i in range(30)])
    c.commit()
    c.close()
    out = ps.status("imessage", cfg=cfg, store=store, tz=TZ, now=TODAY, tailscale=_tailscale())
    assert "messages arrive within ~1 min" in out and "slowest" not in out, out


def test_nothing_landed_in_the_last_hour_says_nothing_about_delay(tmp_path):
    cfg, store = _today(tmp_path, newest=TODAY - 3 * 3600)
    out = ps.status("imessage", cfg=cfg, store=store, tz=TZ, now=TODAY, tailscale=_tailscale())
    assert "no new iMessages since 12:35 PM, 3 h ago" in out and "arrive" not in out, out


def test_quiet_with_the_mac_offline_is_not_called_no_new_messages(tmp_path):
    # offline, nothing can arrive: "no new messages since" would read as all clear
    cfg, store = _today(tmp_path)
    out = ps.status("imessage", cfg=cfg, store=store, tz=TZ, now=TODAY, tailscale=_tailscale(online=False))
    assert "no new iMessages" not in out and "newest message 2:49 PM" in out and "Mac offline" in out, out


def test_a_fresh_message_is_just_the_newest(tmp_path):
    cfg, store = _today(tmp_path, newest=TODAY - 5 * 60)
    out = ps.status("imessage", cfg=cfg, store=store, tz=TZ, now=TODAY, tailscale=_tailscale())
    assert "newest message 3:30 PM, 5 min ago" in out and "no new" not in out, out


def test_the_post_call_sweep(tmp_path):
    out = ps.status("postcall", cfg=_cfg(tmp_path), store=_store(tmp_path), tz=TZ, now=NOW, tailscale=_tailscale())
    assert out.startswith("The post-call sweep is running: last run 2:48 PM, 0 errors, 1 effect failing"), out
    out = ps.status("postcall", cfg=_cfg(tmp_path / "later", sweep_age=3 * 3600), store=_store(tmp_path / "later"),
                    tz=TZ, now=NOW, tailscale=_tailscale())
    assert out.startswith("The post-call sweep looks stalled: last run 11:50 AM, 3 h ago"), out


def test_the_calendar_refresh(tmp_path):
    out = ps.status("calendar", cfg=_cfg(tmp_path), store=_store(tmp_path), tz=TZ, now=NOW, tailscale=_tailscale())
    assert out.startswith("The calendar is fresh: last refreshed 2:30 PM"), out


def test_all_is_one_line_each_and_fast(tmp_path):
    cfg, store = _cfg(tmp_path), _store(tmp_path)
    t0 = time.monotonic()
    out = ps.status("all", cfg=cfg, store=store, tz=TZ, now=NOW, tailscale=_tailscale())
    assert time.monotonic() - t0 < 2.0
    assert [l.split()[0] for l in out.splitlines()] == ["WhatsApp", "iMessage", "The", "The"], out


def test_nothing_configured_says_so_instead_of_guessing(tmp_path):
    out = ps.status("whatsapp", cfg={}, store=str(tmp_path / "gone.db"), tz=TZ, now=NOW, tailscale=lambda: None)
    assert out.startswith("I can't tell whether WhatsApp intake is running"), out


def test_a_hung_tailscale_never_holds_the_answer(tmp_path):
    def hang():
        raise TimeoutError
    out = ps.status("whatsapp", cfg=_cfg(tmp_path), store=_store(tmp_path), tz=TZ, now=NOW, tailscale=hang)
    assert "Mac status unknown" in out


@pytest.mark.parametrize("what", ["whatsapp", "imessage", "postcall", "calendar", "all"])
def test_every_answer_is_read_only(tmp_path, what):
    store = _store(tmp_path)
    before = os.stat(store).st_mtime_ns
    ps.status(what, cfg=_cfg(tmp_path), store=store, tz=TZ, now=NOW, tailscale=_tailscale())
    assert os.stat(store).st_mtime_ns == before


# ---- the replay through Arturo's tools ---------------------------------------------------------------------------
from services.arturo.test_text_turn_brain import P  # noqa: E402,F401 — the shared proxy fixture


def test_replay_the_status_question_is_answered_by_the_status_tool(P, tmp_path, monkeypatch):
    # "I'm curious to know if we're still running intake on WhatsApp messages"
    cfg = tmp_path / "status.json"
    cfg.write_text(json.dumps(_cfg(tmp_path)))
    monkeypatch.setenv(ps.CONFIG_ENV, str(cfg))
    monkeypatch.setenv("ARTURO_MESSAGES_STORE", _store(tmp_path))
    monkeypatch.setenv("ARTURO_TZ", "America/Bogota")
    monkeypatch.setattr(ps, "_tailscale_json", _tailscale())
    monkeypatch.setattr(ps.time, "time", lambda: NOW)
    spec = next(t["function"] for t in P.TOOLS if t["function"]["name"] == "pipeline_status")
    assert "are we still running intake on WhatsApp" in spec["description"]
    t0 = time.monotonic()
    out = P._as_turn({"principal": "fleet"}, P.execute_tool, "pipeline_status", {"what": "whatsapp"})
    assert time.monotonic() - t0 < 2.0
    assert out.startswith("WhatsApp intake is running:"), out
    assert "pipeline_status" not in P._NON_FLEET_ALLOWED


def test_a_locked_store_never_holds_the_answer(tmp_path):
    # codex: the store's 5 s busy timeout would hold a voice answer; a lock costs at most STORE_TIMEOUT_S per source
    store = _store(tmp_path)
    writer = sqlite3.connect(store)
    writer.execute("BEGIN EXCLUSIVE")
    try:
        t0 = time.monotonic()
        out = ps.status("all", cfg=_cfg(tmp_path), store=store, tz=TZ, now=NOW, tailscale=_tailscale())
        assert time.monotonic() - t0 < 2.0
    finally:
        writer.rollback()
        writer.close()
    assert out.startswith("WhatsApp intake is running: last pull 2:09 PM (ok)"), out


def test_a_locked_store_never_holds_the_spoken_answer(P, tmp_path, monkeypatch):
    # follow-up review: the tool looked up the owner's zone first, through the message reader's 5 s busy wait,
    # so a locked store held the voice answer ~5 s before status() even ran (status()'s own test never took it)
    cfg = tmp_path / "status.json"
    cfg.write_text(json.dumps(_cfg(tmp_path)))
    store = _store(tmp_path)
    monkeypatch.setenv(ps.CONFIG_ENV, str(cfg))
    monkeypatch.setenv("ARTURO_MESSAGES_STORE", store)
    monkeypatch.delenv("ARTURO_TZ", raising=False)                # the zone comes from the store
    monkeypatch.setattr(ps, "_tailscale_json", _tailscale())
    monkeypatch.setattr(ps.time, "time", lambda: NOW)
    writer = sqlite3.connect(store)
    writer.execute("BEGIN EXCLUSIVE")
    try:
        t0 = time.monotonic()
        out = P._as_turn({"principal": "fleet"}, P.execute_tool, "pipeline_status", {"what": "whatsapp"})
        assert time.monotonic() - t0 < 2.0, out
        t0 = time.monotonic()
        everything = P._as_turn({"principal": "fleet"}, P.execute_tool, "pipeline_status", {})
        took = time.monotonic() - t0
    finally:
        writer.rollback()
        writer.close()
    assert out.startswith("WhatsApp intake is running:"), out
    # the zone lookup adds one STORE_TIMEOUT_S to status()'s own one-per-source wait, never the reader's 5 s
    assert took < 3 * ps.STORE_TIMEOUT_S + 0.3, took                  # measured 0.91 s; was ~5.9 s
    assert len(everything.splitlines()) == 4, everything


@pytest.mark.parametrize("cfg", [
    {"pull_logs": ["bad"]}, {"pull_logs": {"whatsapp": 7}}, {"expect_every_s": "hourly"}, {"calendar_dir": 3},
    {"postcall_log": ["x"]}, {"mac_host": {"a": 1}},
])
def test_a_garbled_config_answers_every_pipeline_it_can(tmp_path, cfg):
    out = ps.status("all", cfg=cfg, store=_store(tmp_path), tz=TZ, now=NOW, tailscale=_tailscale())
    assert len(out.splitlines()) == 4, out


def test_a_garbled_log_time_is_not_a_crash(tmp_path):
    cfg = _cfg(tmp_path)
    _log(tmp_path / "wa.log", ["2026-99-04T19:00:00Z rc=0 items"], NOW - 60)
    out = ps.status("whatsapp", cfg=cfg, store=_store(tmp_path), tz=TZ, now=NOW, tailscale=_tailscale())
    assert out.startswith("WhatsApp intake is running: last pull 2:49 PM"), out     # the file's own time instead


def test_a_slow_store_query_is_cut_off(tmp_path, monkeypatch):
    # codex r2: the lock timeout does not bound the query itself; a query deadline does
    store = _store(tmp_path)
    c = sqlite3.connect(store)
    c.executemany("INSERT INTO items (id, source, ts) VALUES (?,?,?)",
                  ((f"bulk:{i}", "whatsapp", NOW - i) for i in range(60000)))
    c.commit()
    c.close()
    monkeypatch.setattr(ps, "STORE_QUERY_S", 0.0)
    out = ps.status("whatsapp", cfg=_cfg(tmp_path), store=store, tz=TZ, now=NOW, tailscale=_tailscale())
    assert out.startswith("WhatsApp intake is running: last pull 2:09 PM (ok); Mac online."), out


def test_replay_the_lag_question_through_the_typed_turn(P, tmp_path, monkeypatch):
    # "46 minutes, what's causing that lag?" (iMessage, 12-13 3:35 PM local)
    cfg, store = _today(tmp_path)
    cfgf = tmp_path / "status.json"
    cfgf.write_text(json.dumps(cfg))
    monkeypatch.setenv(ps.CONFIG_ENV, str(cfgf))
    monkeypatch.setenv("ARTURO_MESSAGES_STORE", store)
    monkeypatch.setenv("ARTURO_TZ", "America/Bogota")
    monkeypatch.setattr(ps, "_tailscale_json", _tailscale())
    monkeypatch.setattr(ps.time, "time", lambda: TODAY)
    spec = next(t["function"] for t in P.TOOLS if t["function"]["name"] == "pipeline_status")
    assert "not a delay" in spec["description"] and "never call it lag" in spec["description"], spec["description"]
    out = P._as_turn({"principal": "fleet"}, P.execute_tool, "pipeline_status", {"what": "imessage"})
    assert "no new iMessages since 2:49 PM, 46 min ago" in out and "lag" not in out.lower(), out
