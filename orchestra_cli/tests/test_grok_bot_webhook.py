"""Grok Bot webhook: tell an outside bot app that its mailbox has new mail.

One https POST to the bot app's webhook when the agent's mailbox has NEW pending ids: ids and a
count, never text. Default off; run by `orchestra up` only with [plugins.grok_bot] enabled = true;
URL + key from a mode-600 file in the data dir, never orchestra.toml, never logged.
"""
import json
import os
import sqlite3
import sys
import urllib.error
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from plugins.grok_bot import webhook as hook  # noqa: E402
import plugins.grok_bot as plugin  # noqa: E402


def _db(path, rows):
    c = sqlite3.connect(str(path))
    c.execute("CREATE TABLE messages (id TEXT, to_agent TEXT, status TEXT, tenant_id TEXT, created_at TEXT, "
              "subject TEXT, body TEXT)")
    c.executemany("INSERT INTO messages VALUES (?,?,?,?,?,?,?)", rows)
    c.commit(); c.close()


def _box(tmp_path, url="https://bot.example/hook", key="k-secret"):
    state = tmp_path / "state"; state.mkdir()
    _db(state / "tasks.db", [("m1", "grok-bot", "pending", "operator", "1", "secret subject", "secret body"),
                              ("m2", "gm", "pending", "operator", "2", "x", "y")])
    p = hook.paths(str(tmp_path))
    hook.ensure_env_file(p["env"])
    if url:
        Path(p["env"]).write_text(f"GROKBOT_WEBHOOK_URL={url}\nGROKBOT_WEBHOOK_KEY={key}\n")
    return p


# --- config gate --------------------------------------------------------------------------------
def test_placeholders_and_http_are_not_configured():
    assert hook.webhook_config({}) is None
    assert hook.webhook_config({"GROKBOT_WEBHOOK_URL": "REPLACE_ME", "GROKBOT_WEBHOOK_KEY": "REPLACE_ME"}) is None
    assert hook.webhook_config({"GROKBOT_WEBHOOK_URL": "http://bot.example/h", "GROKBOT_WEBHOOK_KEY": "k"}) is None
    assert hook.webhook_config({"GROKBOT_WEBHOOK_URL": "https://bot.example/h", "GROKBOT_WEBHOOK_KEY": "k"}) == \
        ("https://bot.example/h", "k")


def test_env_file_is_created_mode_600_in_the_data_dir_and_never_overwritten(tmp_path):
    p = hook.paths(str(tmp_path))
    assert p["env"] == str(tmp_path / "state" / "grok-bot-webhook.env")
    hook.ensure_env_file(p["env"])
    assert os.stat(p["env"]).st_mode & 0o777 == 0o600
    Path(p["env"]).write_text("GROKBOT_WEBHOOK_URL=https://bot.example/h\nGROKBOT_WEBHOOK_KEY=k\n")
    hook.ensure_env_file(p["env"])
    assert "https://bot.example/h" in Path(p["env"]).read_text()


# --- one POST per new id, ids + count only, key never logged ----------------------------------------
def test_posts_new_ids_once_with_no_message_text(tmp_path, monkeypatch, capsys):
    p = _box(tmp_path)
    sent_payloads = []
    monkeypatch.setattr(hook, "post_once", lambda url, key, payload, timeout=15.0: sent_payloads.append((url, key, payload)) or 204)
    sent, owing = hook.check_once(p, "grok-bot", "operator", set())
    assert sent == {"m1"} and not owing
    sent, owing = hook.check_once(p, "grok-bot", "operator", sent)               # nothing new: no POST
    assert len(sent_payloads) == 1
    url, key, payload = sent_payloads[0]
    assert payload == {"agent": "grok-bot", "pending": 1, "new_ids": ["m1"],      # never gm's mail
                       "ring_id": hook.ring_id("grok-bot", ["m1"])}
    body = json.dumps(payload)
    assert "secret subject" not in body and "secret body" not in body
    assert "k-secret" not in capsys.readouterr().out


def test_a_failed_post_is_retried_and_not_recorded(tmp_path, monkeypatch, capsys):
    p = _box(tmp_path)
    codes = iter([500, 500, 500, 204])
    monkeypatch.setattr(hook, "post_once", lambda *a, **k: next(codes))
    monkeypatch.setattr(hook.time, "sleep", lambda s: None)
    sent, owing = hook.check_once(p, "grok-bot", "operator", set())
    assert sent == set() and owing
    sent, owing = hook.check_once(p, "grok-bot", "operator", sent)
    assert sent == {"m1"} and not owing
    out = capsys.readouterr().out
    assert "status=500" in out and "k-secret" not in out


def test_nothing_is_posted_unconfigured_or_with_the_kill_file(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(hook, "post_once", lambda *a, **k: calls.append(a) or 204)
    p = _box(tmp_path, url=None)                                            # placeholders
    assert hook.check_once(p, "grok-bot", "operator", set()) == (set(), False)
    Path(p["env"]).write_text("GROKBOT_WEBHOOK_URL=https://bot.example/h\nGROKBOT_WEBHOOK_KEY=k\n")
    Path(p["kill"]).write_text("")
    assert hook.check_once(p, "grok-bot", "operator", set()) == (set(), False)
    assert calls == []


def test_http_error_is_a_status_not_a_crash(monkeypatch):
    def boom(req, timeout=15):
        raise urllib.error.HTTPError(req.full_url, 503, "no", hdrs=None, fp=None)
    monkeypatch.setattr(hook._OPENER, "open", boom)
    assert hook.post_once("https://bot.example/h", "k", {"a": 1}) == 503


def test_without_inotify_it_polls_instead_of_crashing(monkeypatch):
    def no_inotify(*a, **k):
        raise AttributeError("inotify_init1")
    monkeypatch.setattr(hook, "Inotify", no_inotify)
    w = hook.watcher("/tmp/x/tasks.db", poll_s=0.01)
    assert w.wait(5) == set(hook.DB_NAMES)


# --- default off, supervised only when enabled, doctor row, never a chat channel ------------------
def _settings(tmp_path, section=""):
    from orchestra_cli import settings as S
    cfg = tmp_path / "orchestra.toml"
    cfg.write_text(f'[data]\ndir = "{tmp_path / "data"}"\n{section}')
    return S.load_settings(config_path=cfg)


def test_the_supervisor_runs_it_only_when_enabled(tmp_path):
    from orchestra_cli import process_table as PT
    entry = lambda st: [e for e in PT.build_process_table(st) if e.name == "grok_bot_webhook"][0]
    off = entry(_settings(tmp_path))
    assert off.enabled is False
    on = entry(_settings(tmp_path, '[plugins.grok_bot]\nenabled = true\nagent = "my-bot"\n'))
    assert on.enabled is True and on.argv[-2:] == ["--agent", "my-bot"]


def test_doctor_row_off_unconfigured_and_ready(tmp_path):
    raw = {"data": {"dir": str(tmp_path)}}
    assert plugin.status(raw)["level"] == "INFO"
    raw["plugins"] = {"grok_bot": {"enabled": True}}
    row = plugin.status(raw)
    assert row["level"] == "WARN" and "your bot app gives you" in row["fix"]
    (tmp_path / "state").mkdir()
    env = tmp_path / "state" / "grok-bot-webhook.env"
    env.write_text("GROKBOT_WEBHOOK_URL=http://x/h\nGROKBOT_WEBHOOK_KEY=k\n"); env.chmod(0o600)
    assert "not https" in plugin.status(raw)["detail"]
    env.write_text("GROKBOT_WEBHOOK_URL=https://x/h\nGROKBOT_WEBHOOK_KEY=k\n")
    assert plugin.status(raw)["level"] == "OK"


def test_it_is_never_picked_as_the_chat_channel():
    import plugins
    raw = {"plugins": {"grok_bot": {"enabled": True}}}
    assert "grok_bot" not in plugins.KNOWN and "grok_bot" in plugins.NOTIFIERS
    assert plugins.configured_channel(raw) is None


# --- codex review round 1 -----------------------------------------------------------------------
def test_a_redirect_is_never_followed(monkeypatch):
    """An https webhook that redirects (to http://, or anywhere) must not have its redirect followed (the key would travel with it)."""
    import http.server, threading
    hits = []

    class H(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            hits.append((self.path, self.headers.get("Authorization")))
            self.send_response(302); self.send_header("Location", "/elsewhere"); self.end_headers()

        def log_message(self, *a):
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), H)
    t = threading.Thread(target=srv.handle_request); t.start()
    try:
        code = hook.post_once(f"http://127.0.0.1:{srv.server_port}/hook", "k-secret", {"a": 1}, timeout=5)
    finally:
        t.join(5); srv.server_close()
    assert code == 302 and [h[0] for h in hits] == ["/hook"]     # the redirect target was never requested


def test_a_credentials_file_others_can_read_is_not_used(tmp_path, monkeypatch, capsys):
    calls = []
    monkeypatch.setattr(hook, "post_once", lambda *a, **k: calls.append(a) or 204)
    p = _box(tmp_path)
    os.chmod(p["env"], 0o644)
    assert hook.check_once(p, "grok-bot", "operator", set()) == (set(), False) and calls == []
    row = plugin.status({"data": {"dir": str(tmp_path)}, "plugins": {"grok_bot": {"enabled": True}}})
    assert row["level"] == "WARN" and "chmod 600" in row["fix"] and str(tmp_path) not in row["fix"]
    os.chmod(p["env"], 0o600)
    assert hook.check_once(p, "grok-bot", "operator", set())[0] == {"m1"}


# --- several seats, ring log, idempotency, alarms (fast mail loop) --------------------------------

def _seat_box(tmp_path, agent, url):
    p = hook.paths(str(tmp_path), agent=agent)
    hook.ensure_env_file(p["env"])
    Path(p["env"]).write_text(f"GROKBOT_WEBHOOK_URL={url}\nGROKBOT_WEBHOOK_KEY=k-{agent}\n")
    return p


def test_each_seat_rings_its_own_url_with_its_own_ids_and_a_stable_ring_id(tmp_path, monkeypatch):
    state = tmp_path / "state"; state.mkdir()
    _db(state / "tasks.db", [("g1", "grok-bot", "pending", "operator", "1", "s", "b"),
                              ("r1", "runday", "pending", "operator", "2", "s", "b"),
                              ("r2", "runday", "pending", "operator", "3", "s", "b")])
    posts = []
    monkeypatch.setattr(hook, "post_once", lambda url, key, payload, timeout=15.0: posts.append((url, key, payload)) or 204)
    pg, pr = _seat_box(tmp_path, "grok-bot", "https://g.example/h"), _seat_box(tmp_path, "runday", "https://r.example/h")
    assert pg["env"].endswith("grok-bot-webhook.env") and pr["env"].endswith("runday-webhook.env")
    hook.check_once(pg, "grok-bot", "operator", set(), seat={})
    hook.check_once(pr, "runday", "operator", set(), seat={})
    assert [(u, k, sorted(pl["new_ids"])) for u, k, pl in posts] == [
        ("https://g.example/h", "k-grok-bot", ["g1"]), ("https://r.example/h", "k-runday", ["r1", "r2"])]
    assert posts[1][2]["ring_id"] == hook.ring_id("runday", ["r2", "r1"]), "same seat + ids = same ring_id, any order"
    assert hook.ring_id("runday", ["r1"]) != hook.ring_id("grok-bot", ["r1"])
    assert all("s" != v for _, _, pl in posts for v in pl.values()), "never the subject or body"


def test_the_ring_id_goes_out_as_the_idempotency_key_header(monkeypatch):
    import http.server, threading
    seen = {}

    class H(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            seen["key"] = self.headers.get("Idempotency-Key")
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            self.send_response(204); self.end_headers()

        def log_message(self, *a):
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.handle_request, daemon=True).start()
    try:
        code = hook.post_once(f"http://127.0.0.1:{srv.server_port}/h", "k", {"new_ids": ["m1"], "ring_id": "abc123"}, timeout=5)
    finally:
        srv.server_close()
    assert code == 204 and seen["key"] == "abc123"


def test_an_accepted_ring_is_logged_with_ids_and_ms_time_a_failed_one_is_not(tmp_path, monkeypatch):
    p = _box(tmp_path)
    codes = iter([500, 500, 500, 204])
    monkeypatch.setattr(hook, "post_once", lambda *a, **k: next(codes))
    monkeypatch.setattr(hook.time, "sleep", lambda s: None)
    seat = {}
    hook.check_once(p, "grok-bot", "operator", set(), seat=seat, now=lambda: 1797000000.123)
    assert not Path(p["rings"]).exists() and seat["fails"] == 1
    hook.check_once(p, "grok-bot", "operator", set(), attempts=1, seat=seat, now=lambda: 1797000000.123)
    lines = [json.loads(x) for x in Path(p["rings"]).read_text().splitlines()]
    assert lines == [{"ts": "2026-12-11T14:40:00.123+00:00", "agent": "grok-bot", "ids": ["m1"]}]
    assert seat["fails"] == 0 and seat["rung_at"] == {"m1": 1797000000.123}
    assert json.loads(Path(p["state"]).read_text())["rung_at"] == {"m1": 1797000000.123}


def test_alarms_fire_once_each_and_name_ids_only():
    seat = {"fails": 3, "pending": {"m1", "m2"}, "rung_at": {"m1": 1000.0, "m2": 1250.0}}
    first = hook.alarms_due("runday", seat, now=1100.0)             # m1 rung 100 s ago: not late yet
    assert [s for s, _ in first] == ["doorbell: runday ring failing (3 passes in a row)", ]
    assert hook.alarms_due("runday", seat, now=1101.0) == [], "the failure alarm is not repeated"
    seat["fails"] = 0
    late = hook.alarms_due("runday", seat, now=1310.0)              # m1 rung 310 s ago, m2 only 60 s
    assert len(late) == 1 and "m1" in late[0][1] and "m2" not in late[0][1]
    assert hook.alarms_due("runday", seat, now=1600.0)[0][1].endswith("m2."), "m2 later, once"
    assert hook.alarms_due("runday", seat, now=2000.0) == []
    seat["fails"] = 3
    assert len(hook.alarms_due("runday", seat, now=2001.0)) == 1, "after a success the failure alarm re-arms"
    seat2 = {"fails": 0, "pending": set(), "rung_at": {"m9": 0.0}}
    assert hook.alarms_due("grok-bot", seat2, now=9999.0) == [], "a read message never alarms"


def test_the_supervisor_rings_every_listed_seat_and_names_the_alarm_seat(tmp_path):
    from orchestra_cli import process_table as PT
    entry = lambda st: [e for e in PT.build_process_table(st) if e.name == "grok_bot_webhook"][0]
    on = entry(_settings(tmp_path, '[plugins.grok_bot]\nenabled = true\nagents = ["grok-bot", "runday"]\nalarm_to = "gm"\n'))
    assert on.argv[-6:] == ["--alarm-to", "gm", "--agent", "grok-bot", "--agent", "runday"]


def test_once_rings_every_seat_from_the_command_line(tmp_path, monkeypatch):
    state = tmp_path / "state"; state.mkdir()
    _db(state / "tasks.db", [("g1", "grok-bot", "pending", "operator", "1", "s", "b"),
                              ("r1", "runday", "pending", "operator", "2", "s", "b")])
    _seat_box(tmp_path, "grok-bot", "https://g.example/h"); _seat_box(tmp_path, "runday", "https://r.example/h")
    monkeypatch.setenv("ORCHESTRA_DIR", str(tmp_path))
    monkeypatch.delenv("MSG_DB_PATH", raising=False)
    posts = []
    monkeypatch.setattr(hook, "post_once", lambda url, key, payload, timeout=15.0: posts.append(url) or 204)
    monkeypatch.setattr(hook, "pending_ids", lambda db, agent, tenant: [i for i, a in (("g1", "grok-bot"), ("r1", "runday")) if a == agent])
    assert hook.main(["--once", "--agent", "grok-bot", "--agent", "runday"]) == 0
    assert posts == ["https://g.example/h", "https://r.example/h"]
    rings = [json.loads(x)["agent"] for x in (tmp_path / "logs" / "doorbell-rings.jsonl").read_text().splitlines()]
    assert rings == ["grok-bot", "runday"]


def test_a_single_custom_agent_keeps_the_original_files(tmp_path, monkeypatch):
    # Upgrade safety: an install with agent = "my-bot" keeps grok-bot-webhook.env (URL, key) and its sent ids.
    state = tmp_path / "state"; state.mkdir()
    _db(state / "tasks.db", [("b1", "my-bot", "pending", "operator", "1", "s", "b")])
    legacy = hook.paths(str(tmp_path))
    hook.ensure_env_file(legacy["env"])
    Path(legacy["env"]).write_text("GROKBOT_WEBHOOK_URL=https://mine.example/h\nGROKBOT_WEBHOOK_KEY=k\n")
    monkeypatch.setenv("ORCHESTRA_DIR", str(tmp_path)); monkeypatch.delenv("MSG_DB_PATH", raising=False)
    posts = []
    monkeypatch.setattr(hook, "post_once", lambda url, key, payload, timeout=15.0: posts.append(url) or 204)
    monkeypatch.setattr(hook, "pending_ids", lambda db, agent, tenant: ["b1"] if agent == "my-bot" else [])
    assert hook.main(["--once", "--agent", "my-bot"]) == 0
    assert posts == ["https://mine.example/h"]
    assert not (state / "my-bot-webhook.env").exists()
    assert json.loads(Path(legacy["state"]).read_text())["sent"] == ["b1"]


def test_a_seat_in_backoff_waits_even_on_fresh_mail_and_healthy_seats_go_first():
    seats = {"broken": {"owing": True, "next_try": 100.0}, "ok-a": {"owing": False}, "due": {"owing": True, "next_try": 10.0}}
    assert hook.seats_due(seats, fresh_mail=True, timed_out=False, now=50.0) == ["ok-a", "due"]
    assert hook.seats_due(seats, fresh_mail=False, timed_out=True, now=50.0) == ["ok-a", "due"]
    assert hook.seats_due(seats, fresh_mail=False, timed_out=False, now=50.0) == ["due"], "a non-mail wake: only owed seats due"
    assert hook.seats_due(seats, fresh_mail=True, timed_out=False, now=150.0) == ["ok-a", "broken", "due"]


def test_read_mail_drops_out_of_the_unread_tracking(tmp_path, monkeypatch):
    p = _box(tmp_path)
    monkeypatch.setattr(hook, "post_once", lambda *a, **k: 204)
    seat = {"rung_at": {"m1": 1.0, "gone": 1.0}, "unread_alarmed": {"gone", "m1"}}
    hook.check_once(p, "grok-bot", "operator", {"m1"}, seat=seat)
    assert seat["rung_at"] == {"m1": 1.0} and seat["unread_alarmed"] == {"m1"}


def test_doctor_checks_every_seat(tmp_path):
    raw = {"data": {"dir": str(tmp_path)}, "plugins": {"grok_bot": {"enabled": True, "agents": ["grok-bot", "runday"]}}}
    state = tmp_path / "state"; state.mkdir(exist_ok=True)
    for seat in ("grok-bot", "runday"):
        f = state / f"{seat}-webhook.env"
        f.write_text("GROKBOT_WEBHOOK_URL=https://x.example/h\nGROKBOT_WEBHOOK_KEY=k\n"); os.chmod(f, 0o600)
    assert plugin.status(raw)["level"] == "OK"
    (state / "runday-webhook.env").write_text("GROKBOT_WEBHOOK_URL=REPLACE_ME\nGROKBOT_WEBHOOK_KEY=REPLACE_ME\n")
    row = plugin.status(raw)
    assert row["level"] == "WARN" and row["detail"].startswith("runday:")


def test_dropping_to_one_seat_never_rings_with_another_seats_url(tmp_path):
    # agents = ["grok-bot", "runday"] -> ["runday"]: runday keeps runday-webhook.env, never grok-bot's URL + key.
    state = tmp_path / "state"; state.mkdir()
    for seat, url in (("grok-bot", "https://g.example/h"), ("runday", "https://r.example/h")):
        f = state / f"{seat}-webhook.env"; f.write_text(f"GROKBOT_WEBHOOK_URL={url}\nGROKBOT_WEBHOOK_KEY=k\n"); os.chmod(f, 0o600)
    p = hook.paths(str(tmp_path), agent="runday", shared=True)
    assert p["env"].endswith("runday-webhook.env") and p["state"].endswith("runday-webhook.json")
    raw = {"data": {"dir": str(tmp_path)}, "plugins": {"grok_bot": {"enabled": True, "agents": ["runday"]}}}
    assert plugin._env_path(raw).endswith("runday-webhook.env"), "doctor reads the same file"
    assert hook.paths(str(tmp_path), agent="my-bot", shared=True)["env"].endswith("grok-bot-webhook.env"), \
        "a one-seat install with no file of its own keeps the original"


def test_an_alarm_that_could_not_be_sent_is_tried_again_and_a_sent_one_survives_a_restart(tmp_path, monkeypatch):
    seat = {"fails": 3, "pending": {"m1"}, "rung_at": {"m1": 0.0}}
    assert hook.alarms_due("runday", seat, now=1000.0, send=lambda s, b: False) == []
    assert not seat.get("fail_alarmed") and not seat.get("unread_alarmed"), "nothing marked when the mail failed"
    sent = []
    assert len(hook.alarms_due("runday", seat, now=1001.0, send=lambda s, b: sent.append(s) or True)) == 2
    assert hook.alarms_due("runday", seat, now=1002.0, send=lambda s, b: sent.append(s) or True) == []
    doc = hook._state_doc({"m1"}, seat)
    assert doc["fail_alarmed"] is True and doc["unread_alarmed"] == ["m1"]
    # a restart loads the marks back: nothing fires again
    p = _box(tmp_path)
    Path(p["state"]).write_text(json.dumps(doc))
    st0 = hook.load_state(p["state"])
    reloaded = {"fails": 3, "pending": {"m1"}, "rung_at": st0["rung_at"] if "rung_at" in st0 else {"m1": 0.0},
                "fail_alarmed": bool(st0.get("fail_alarmed")), "unread_alarmed": set(st0.get("unread_alarmed") or [])}
    assert hook.alarms_due("runday", reloaded, now=1003.0, send=lambda s, b: sent.append(s) or True) == []
    assert len(sent) == 2


def test_a_new_failure_streak_alarms_again_after_a_success_even_across_a_restart(tmp_path, monkeypatch):
    p = _box(tmp_path)
    monkeypatch.setattr(hook.time, "sleep", lambda s: None)
    seat = {"fails": 3, "fail_alarmed": True}                     # streak 1 already alarmed
    monkeypatch.setattr(hook, "post_once", lambda *a, **k: 204)
    hook.check_once(p, "grok-bot", "operator", set(), attempts=1, seat=seat)    # a successful ring ends it
    saved = hook.load_state(p["state"])
    assert "fail_alarmed" not in saved, "the cleared mark is what is saved"
    # restart: load as main does, then three failing passes
    seat = {"rung_at": dict(saved.get("rung_at") or {}), "fails": int(saved.get("fails") or 0),
            "fail_alarmed": bool(saved.get("fail_alarmed")), "unread_alarmed": set(saved.get("unread_alarmed") or [])}
    c = sqlite3.connect(p["db"]); c.execute("INSERT INTO messages VALUES ('m9','grok-bot','pending','operator','9','s','b')")
    c.commit(); c.close()
    monkeypatch.setattr(hook, "post_once", lambda *a, **k: 500)
    for _ in range(3):
        hook.check_once(p, "grok-bot", "operator", {"m1"}, attempts=1, seat=seat)
    fired = hook.alarms_due("grok-bot", seat, now=0.0)
    assert [s for s, _ in fired] == ["doorbell: grok-bot ring failing (3 passes in a row)"]


def test_mail_under_a_tenant_it_does_not_read_is_named_once_with_counts_only(tmp_path, monkeypatch, capsys):
    # A seat whose mail is stored under another tenant would otherwise never ring and never say why.
    p = _box(tmp_path)
    c = sqlite3.connect(p["db"])
    c.executemany("INSERT INTO messages VALUES (?,?,?,?,?,?,?)",
                  [("s1", "grok-bot", "pending", "acme", "3", "secret subject", "secret body"),
                   ("s2", "grok-bot", "pending", "acme", "4", "x", "y"),
                   ("g1", "gm", "pending", "acme", "5", "x", "y")])          # another seat's mail: not counted
    c.commit(); c.close()
    monkeypatch.setattr(hook, "post_once", lambda *a, **k: 204)
    seat = {}
    hook.check_once(p, "grok-bot", "operator", set(), seat=seat)
    out = capsys.readouterr().out
    assert "2 pending row(s) for grok-bot under tenant(s) ['acme'] are NOT read here" in out
    assert "secret" not in out and "s1" not in out
    hook.check_once(p, "grok-bot", "operator", {"m1"}, seat=seat)           # unchanged: said once
    assert "NOT read here" not in capsys.readouterr().out
    c = sqlite3.connect(p["db"]); c.execute("UPDATE messages SET status='acknowledged' WHERE tenant_id='acme'")
    c.commit(); c.close()
    hook.check_once(p, "grok-bot", "operator", {"m1"}, seat=seat)
    assert "NOT read here" not in capsys.readouterr().out
    assert seat["other_tenants"] == {}
