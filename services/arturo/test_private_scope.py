"""private_scope.py's own rules: which apps and tools are private (config, not literals), the private-id registry and
the in-memory private conversation store (TTL after the last turn; nothing on disk)."""
import json
import os

import pytest
from types import SimpleNamespace as NS

from services.arturo import private_scope as ps


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def test_progress_is_private_by_default_and_the_set_is_config(monkeypatch):
    monkeypatch.delenv(ps.APPS_ENV, raising=False)
    monkeypatch.delenv(ps.TOOL_PREFIXES_ENV, raising=False)
    assert ps.private_app("progress") and not ps.private_app("spending-tracker") and not ps.private_app(None)
    assert ps.private_tool("progress_log_answer") and not ps.private_tool("spending_month_summary")
    monkeypatch.setenv(ps.APPS_ENV, "progress, spending-tracker")
    monkeypatch.setenv(ps.TOOL_PREFIXES_ENV, "progress_,spending_")
    assert ps.private_app("spending-tracker") and ps.private_tool("spending_month_summary")


def test_a_context_or_frame_in_a_private_app_is_private():
    assert ps.private_context({"route": "/progress/checkin", "app": "progress"})
    assert ps.private_context({"type": "context", "app": "progress", "host": {"route": "/p"}})
    assert ps.private_context({"host": {"app": "progress"}})
    assert not ps.private_context({"route": "/approvals"}) and not ps.private_context(None)


@pytest.mark.parametrize("raw, want", [("60", 60.0), ("0", ps.DEFAULT_TTL_S), ("-5", ps.DEFAULT_TTL_S),
                                       ("nan", ps.DEFAULT_TTL_S), ("inf", ps.DEFAULT_TTL_S), ("x", ps.DEFAULT_TTL_S)])
def test_the_ttl_is_config_and_a_bad_value_keeps_the_default(monkeypatch, raw, want):
    monkeypatch.setenv(ps.TTL_ENV, raw)
    assert ps.ttl_s() == want


def test_the_registry_marks_once_stays_private_while_used_and_forgets_after_the_ttl():
    c = Clock()
    r = ps.Registry(clock=c, ttl=100)
    assert r.mark("c1", "tool") is True and r.mark("c1", "app") is False and r.why("c1") == "tool"
    c.t += 90
    assert r.has("c1")                        # touched: the clock restarts
    c.t += 90
    assert r.has("c1")
    c.t += 101
    assert not r.has("c1") and not r.has("") and r.mark("", "app") is False


def test_ephemeral_threads_keep_the_last_turns_in_memory_and_drop_them_after_the_ttl(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    c = Clock()
    e = ps.EphemeralThreads(clock=c, ttl=100, max_turns=3)
    for i in range(5):
        e.append("c1", "user", f"turn {i}")
    assert [r["content"] for r in e.history("c1")] == ["turn 2", "turn 3", "turn 4"]
    assert [r["content"] for r in e.history("c1", 1)] == ["turn 4"]
    e.append("c1", "assistant", "  ")                    # nothing to keep
    assert len(e.history("c1")) == 3
    c.t += 101
    assert e.history("c1") == [] and e.ids() == set()
    assert os.listdir(tmp_path) == []                    # nothing was written anywhere


def test_the_call_marker_holds_ids_only_with_mode_600_and_prunes_old_entries(tmp_path):
    p = str(tmp_path / "private-calls.json")
    assert ps.mark_calls(["vc_client_abc", ""], "tool", path=p, now=1_000.0)
    assert ps.call_marked(["nope", "vc_client_abc"], path=p) and not ps.call_marked(["nope"], path=p)
    assert oct(os.stat(p).st_mode & 0o777) == "0o600"
    ps.mark_calls(["vc_client_new"], "app", path=p, now=1_000.0 + ps.MARKER_KEEP_S + 1)
    assert not ps.call_marked(["vc_client_abc"], path=p) and ps.call_marked(["vc_client_new"], path=p)
    assert ps.journal_id("conv-1").startswith("vc_client_") and len(ps.journal_id("conv-1")) == 22


def test_a_marker_outlives_a_late_call_ended_post_by_days(tmp_path):
    # iOS can post call-ended late (offline queue, retry): a pruned marker would let that post write the words.
    p = str(tmp_path / "private-calls.json")
    ps.mark_calls(["vc_client_old"], "tool", path=p, now=1_000.0)
    ps.mark_calls(["vc_client_new"], "app", path=p, now=1_000.0 + 3 * 24 * 3600)
    assert ps.call_marked(["vc_client_old"], path=p)
    assert ps.MARKER_KEEP_S >= 7 * 24 * 3600


def test_one_private_app_list_lives_in_host_page_and_private_scope_reads_it(monkeypatch):
    from services.arturo import host_page
    monkeypatch.delenv(host_page.PRIVATE_APPS_ENV, raising=False)
    assert host_page.private_apps() == frozenset({"progress"}) == ps.apps()
    monkeypatch.setenv(host_page.PRIVATE_APPS_ENV, "progress, fin")
    assert host_page.private_apps() == frozenset({"progress", "fin"}) == ps.apps()
    assert ps.APPS_ENV == host_page.PRIVATE_APPS_ENV
    monkeypatch.setattr(host_page, "private_apps", lambda: frozenset({"only-this"}))
    assert ps.private_app("only-this") and not ps.private_app("progress")


def test_strip_words_keeps_numbers_and_ids_and_drops_anything_said():
    rep = {"conversation_id": "conv-1", "billed_s": 12.5, "ok": True, "claims": [["I saved it for you", None]],
           "last_ask": "mark it away", "model": "gpt-live-1.1", "nested": {"said": "two words", "frames": 3}}
    out = ps.strip_words(rep)
    assert out == {"conversation_id": "conv-1", "billed_s": 12.5, "ok": True, "model": "gpt-live-1.1",
                   "nested": {"frames": 3}}


def test_strip_words_drops_single_words_numbers_and_flags_it_does_not_know():
    said = {"mood": "anxious", "med": "sertraline", "weight": 82.4, "took_it": True, "steps": 4}
    rep = {"conversation_id": "conv-1", "tool_calls": [{"name": "progress_log", "args": said, "ok": True}],
           **said, "reason": "the caller said bye", "close_reason": "hangup", "uplink": {"stalls": 2, "audio_s": 9.5}}
    out = ps.strip_words(rep)
    blob = json.dumps(out)
    for w in ("anxious", "sertraline", "82.4", "took_it", "mood", "med", "weight", "steps", "bye"):
        assert w not in blob
    assert out["tool_calls"] == [{"name": "progress_log", "ok": True}] and out["close_reason"] == "hangup"
    assert out["uplink"] == {"stalls": 2, "audio_s": 9.5}


def test_a_deleted_chat_leaves_the_call_trace_and_the_service_log_too(tmp_path):
    from services.arturo import thread_delete as td
    said = "the lighthouse keeper in Oaxaca owes me nine blue kites"
    gone = {"id": "c1", "messages": [{"role": "user", "content": said}, {"role": "assistant", "content": "ok"}]}
    trace = tmp_path / "voice-call-trace.jsonl"
    trace.write_text(json.dumps({"user": said, "assistant": "x"}) + "\n" + json.dumps({"user": "other", "assistant": "y"}) + "\n")
    assert td.purge_trace_log(trace, gone) == 1 and said not in trace.read_text() and "other" in trace.read_text()
    svc = tmp_path / "arturo.log"
    svc.write_text(f"INFO EXECUTING TOOL: remember_note({{'note': '{said}'}})\nINFO ok\nINFO keep me\n")
    ino = os.stat(svc).st_ino
    assert td.scrub_text_log(svc, gone) == 1
    assert said not in svc.read_text() and "keep me" in svc.read_text()
    assert os.stat(svc).st_ino == ino                     # rewritten in place: the service keeps appending to it


def _mark_many(path, tag, n):
    from services.arturo import private_scope as ps2
    for i in range(n):
        for _ in range(50):                  # the lock wait is bounded (LOCK_WAIT_S): a busy lock is a retry, as in
            if ps2.mark_calls([f"vc_{tag}_{i}"], "tool", path=path):     # mark_calls_sure
                break


def test_two_processes_marking_at_once_lose_no_entry(tmp_path):
    import multiprocessing
    p = str(tmp_path / "private-calls.json")
    ctx = multiprocessing.get_context("fork")
    procs = [ctx.Process(target=_mark_many, args=(p, t, 150)) for t in ("a", "b")]
    for pr in procs:
        pr.start()
    for pr in procs:
        pr.join(60)
    assert len(json.load(open(p))) == 300


def test_a_corrupt_marker_repairs_itself_at_the_first_read_without_waiting_for_a_mark(tmp_path, caplog):
    import time as _t
    p = tmp_path / "private-calls.json"
    p.write_text("{not json")
    before = _t.time() - 60
    assert ps.call_state(["vc_client_any"], path=str(p)) == "ordinary"                # a turn: ordinary at once
    asides = list(tmp_path.glob("private-calls.json.corrupt-*"))
    assert len(asides) == 1 and asides[0].read_text() == "{not json"                  # kept for a person
    assert ps.RECOVERED_KEY in json.loads(p.read_text())
    assert ps.call_state(["vc_client_y"], started=before, path=str(p)) == "unknown"   # maybe private before
    assert ps.call_state(["vc_client_y"], started=_t.time() + 60, path=str(p)) == "ordinary"   # started after
    assert ps.mark_calls(["vc_client_x"], "app", path=str(p))
    assert ps.call_state(["vc_client_x"], path=str(p)) == "private"
    assert ps.call_state(["vc_client_x"], path=str(tmp_path / "absent.json")) == "ordinary"
    assert "PRIVATE-MARKER-CORRUPT" in caplog.text


def test_recover_corrupt_repairs_only_a_corrupt_marker(tmp_path):
    p = tmp_path / "private-calls.json"
    assert ps.recover_corrupt(str(p)) is False and not p.exists()                     # none: nothing to repair
    p.write_text(json.dumps({"vc_client_a": {"since": 1.0, "why": "app"}}))
    assert ps.recover_corrupt(str(p)) is False and "vc_client_a" in p.read_text()     # a good one is left alone
    p.write_text("[1, 2]")
    assert ps.recover_corrupt(str(p)) is True and ps.RECOVERED_KEY in json.loads(p.read_text())


def test_the_recovery_never_expires_into_ordinary(tmp_path):
    import json as _j
    import time as _t
    p = tmp_path / "private-calls.json"
    old = _t.time() - ps.MARKER_KEEP_S - 10
    p.write_text(_j.dumps({ps.RECOVERED_KEY: {"since": old, "why": "corrupt"}}))
    assert ps.call_state(["vc_client_y"], started=old - 60, path=str(p)) == "expired"
    assert ps.call_state(["vc_client_y"], started=old + 60, path=str(p)) == "ordinary"
    assert ps.mark_calls(["vc_client_z"], "app", path=str(p))                         # a write never prunes it
    assert ps.RECOVERED_KEY in _j.loads(p.read_text())
    assert ps.call_state(["vc_client_y"], started=old - 60, path=str(p)) == "expired"


def test_a_failed_copy_aside_leaves_the_corrupt_marker_in_place(tmp_path, monkeypatch):
    import shutil
    p = tmp_path / "private-calls.json"
    p.write_text("{not json")
    monkeypatch.setattr(shutil, "copyfile", lambda a, b: (_ for _ in ()).throw(OSError("no space")))
    assert ps.mark_calls(["vc_client_x"], "app", path=str(p)) is False
    assert p.read_text() == "{not json" and ps.call_state(["vc_client_x"], path=str(p)) == "unknown"


@pytest.fixture()
def fresh_retry(monkeypatch, tmp_path):
    monkeypatch.setenv(ps.MARKER_ENV, str(tmp_path / "private-calls.json"))
    monkeypatch.setattr(ps, "_PENDING", {})
    monkeypatch.setattr(ps, "_WORKER", [None])
    monkeypatch.setattr(ps.time, "sleep", lambda s: None)
    started = []
    monkeypatch.setattr(ps.threading, "Thread", lambda **k: started.append(k) or NS(start=lambda: None,
                                                                                    is_alive=lambda: True))
    return started


def test_a_failed_mark_joins_one_retry_worker_and_lands(monkeypatch, fresh_retry, tmp_path):
    calls = []
    ok = [False]
    monkeypatch.setattr(ps, "mark_calls", lambda ids, why, path=None: calls.append(list(ids)) or ok[0])
    for _ in range(5):                                       # a private call marks on every turn
        assert ps.mark_calls_sure(["vc_client_r", "conv-r"], "app") is False
    assert len(fresh_retry) == 1 and {i for _p, i in ps._PENDING} == {"vc_client_r", "conv-r"}
    assert len(calls) == 3                                    # later turns wait for the worker, no inline marks
    ok[0] = True
    assert ps._retry_pass() == 0 and ps._PENDING == {}
    import time as _t
    fresh = {"since": _t.time(), "why": "app"}
    (tmp_path / "private-calls.json").write_text(json.dumps({"vc_client_r": fresh, "conv-r": fresh}))   # it wrote
    n = len(calls)
    assert ps.mark_calls_sure(["vc_client_r", "conv-r"], "app") is True and len(calls) == n   # held: no lock taken


def test_a_mark_waiting_past_the_retry_window_is_given_up(monkeypatch, fresh_retry, caplog):
    import logging
    monkeypatch.setattr(ps, "mark_calls", lambda ids, why, path=None: False)
    lg = logging.getLogger("t-retry")
    ps.mark_calls_sure(["vc_client_g"], "app", lg)
    assert ps._retry_pass(now=ps.time.monotonic() + ps.MARK_RETRY_FOR_S + 1) == 0
    assert "PRIVATE-MARK-GAVE-UP" in caplog.text


def test_a_writer_in_this_process_never_waits_long_for_another(tmp_path):
    import time as _t
    with ps._MARKER_LOCK:
        t0 = _t.monotonic()
        assert ps.mark_calls(["vc_client_l"], "app", path=str(tmp_path / "m.json")) is False
        assert _t.monotonic() - t0 < ps.LOCK_WAIT_S + 0.5


def test_an_unreadable_marker_is_unknown_and_never_overwritten(tmp_path):
    p = tmp_path / "private-calls.json"
    p.mkdir()                                                        # reading it raises (an OSError, like EMFILE)
    assert ps.call_state(["vc_client_any"], path=str(p)) == "unknown"
    assert ps.mark_calls(["vc_client_z"], "app", path=str(p)) is False and p.is_dir()
    (tmp_path / "ro").mkdir(mode=0o500)
    assert ps.mark_calls(["vc_client_z"], "app", path=str(tmp_path / "ro" / "m.json")) is False


def test_a_writer_never_waits_long_for_the_lock(tmp_path):
    import fcntl
    import time as _t
    p = str(tmp_path / "private-calls.json")
    with open(p + ".lock", "a") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        t0 = _t.monotonic()
        assert ps.mark_calls(["vc_client_l"], "app", path=p) is False
        assert _t.monotonic() - t0 < ps.LOCK_WAIT_S + 0.5


def test_a_short_reply_never_matches_another_calls_lines(tmp_path):
    from services.arturo import thread_delete as td
    trace = tmp_path / "voice-call-trace.jsonl"
    trace.write_text(json.dumps({"user": "yes", "assistant": "Done."}) + "\n"
                     + json.dumps({"user": "move my dentist to Friday", "assistant": "ok"}) + "\n")
    gone = {"messages": [{"role": "user", "content": "yes"}, {"role": "user", "content": "move my dentist to Friday"}]}
    assert td.purge_trace_log(trace, gone) == 1 and '"yes"' in trace.read_text()
    live = tmp_path / "voice-live-call.json"
    live.write_text(json.dumps({"turns": [{"role": "user", "text": "yes"}]}))
    unified = tmp_path / "unified.jsonl"
    unified.write_text(json.dumps({"ts": "2026-12-18T00:00:00+00:00", "role": "operator", "content": "yes"}) + "\n")
    assert ps.purge_turn(unified, live, "conv-x", 0.0, "yes", now=1.0) == 0
    assert live.exists() and "yes" in unified.read_text()


def test_a_marker_that_is_not_utf8_is_corrupt_and_repaired_never_raises(tmp_path, monkeypatch):
    import time as _t
    p = tmp_path / "private-calls.json"
    monkeypatch.setenv(ps.MARKER_ENV, str(p))
    p.write_bytes(b"\xff\xfe{")
    assert ps.call_state(["vc_client_u"], started=_t.time() - 60) == "unknown"        # repaired; started before
    assert ps.RECOVERED_KEY in json.loads(p.read_text())
    p.write_bytes(b"\xff\xfe{")
    assert ps.mark_calls_sure(["vc_client_u"], "app") is True and "vc_client_u" in json.loads(p.read_text())


def test_an_inline_mark_refreshes_an_entry_past_the_marker_keep(tmp_path, monkeypatch):
    import time as _t
    p = tmp_path / "private-calls.json"
    monkeypatch.setenv(ps.MARKER_ENV, str(p))
    old = _t.time() - ps.MARKER_KEEP_S - 5
    p.write_text(json.dumps({"conv-old": {"since": old, "why": "app"}}))
    assert ps.mark_calls_sure(["conv-old"], "app") is True
    assert json.loads(p.read_text())["conv-old"]["since"] > old                       # pruned and marked anew


def test_a_failed_copy_aside_leaves_no_empty_aside_file(tmp_path, monkeypatch):
    import shutil
    p = tmp_path / "private-calls.json"
    p.write_text("{not json")

    def half(a, b):
        open(b, "w").close()
        raise OSError("no space")
    monkeypatch.setattr(shutil, "copyfile", half)
    assert ps.recover_corrupt(str(p)) is False
    assert list(tmp_path.glob("private-calls.json.corrupt-*")) == []


@pytest.mark.parametrize("raw", ['{"a": {"since": "soon"}}', '{"a": true}', "[" * 100000 + "]" * 100000,
                                 '{"a": {"since": 1' + "0" * 400 + '}}'])
def test_a_marker_whose_entries_are_not_marks_is_corrupt_and_repaired(tmp_path, raw):
    p = tmp_path / "private-calls.json"
    p.write_text(raw)
    assert ps.call_state(["vc_client_q"], path=str(p)) == "ordinary"                  # repaired, never raises
    assert ps.mark_calls(["vc_client_q"], "app", path=str(p)) is True
    assert ps.call_state(["vc_client_q"], path=str(p)) == "private"
