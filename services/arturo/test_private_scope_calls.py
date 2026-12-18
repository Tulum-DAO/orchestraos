"""A private app's CALLS on the relay side (private_scope.py S1/S4 through arturo-proxy's journals, finalize, call
threads and stream_relay's uplink tap). A call marked private (by this process, or by the native server through the
id-only marker) keeps no words in its journal, never reaches gm, writes no call card or thread lines, and keeps no
raw audio; a call that turned private mid-way loses what it already wrote."""
import json
import time
from types import SimpleNamespace as NS

import pytest

from services.arturo import call_threads as CT
from services.arturo import private_scope as ps
from services.arturo import stream_relay as SR
from services.arturo.test_private_scope_relay import FAKE, R, _sweep  # noqa: F401 — fixtures + the sweep
from services.arturo.test_text_turn_brain import P  # noqa: F401
from services.arturo.thread_store import ThreadStore


@pytest.fixture()
def C(R, tmp_path, monkeypatch):
    monkeypatch.setenv(ps.MARKER_ENV, str(tmp_path / "arturo" / "private-calls.json"))
    vc = tmp_path / "voice-calls"
    vc.mkdir()
    monkeypatch.setattr(R, "VOICE_CALLS_DIR", vc)
    injected = []
    from services.arturo import endcall
    monkeypatch.setattr(endcall, "inject_to_gm", lambda *a, **k: injected.append((a, k)) or True)
    monkeypatch.setattr(R, "_settle_for_finalize", lambda **k: None)
    R._injected = injected
    return R


def _client_journal(R, conv, private=None):
    cid = ps.journal_id(conv)
    d = {"call_id": cid, "conv_id": conv, "source": "client", "status": "ended", "started_at": time.time() - 60,
         "ended_at": time.time(), "turns": [{"role": "user", "text": FAKE, "ts": 1.0},
                                            {"role": "arturo", "text": "Saved.", "ts": 2.0}]}
    if private is not None:
        d["private"] = private
    p = R.VOICE_CALLS_DIR / f"{cid}.json"
    p.write_text(json.dumps(d))
    return p


def test_the_control_an_ordinary_call_is_finalized_with_its_words(C, tmp_path):
    p = _client_journal(C, "conv-plain")
    C.finalize_from_client(conv_id="conv-plain")
    assert FAKE in p.read_text()


@pytest.mark.parametrize("how", ["marker", "journal-flag"])
def test_a_private_call_ends_with_no_words_no_gm_digest_and_no_card(C, tmp_path, how):
    p = _client_journal(C, "conv-priv", private=True if how == "journal-flag" else None)
    if how == "marker":
        ps.mark_calls([ps.journal_id("conv-priv")], "tool")              # what the native server writes
    assert C.finalize_from_client(conv_id="conv-priv") is True
    d = json.loads(p.read_text())
    assert d["private"] is True and d["status"] == "ended" and "turns" not in d and d["turn_count"] == 2
    assert C._injected == [] and _sweep(tmp_path) == []


def test_the_watchdog_finalize_of_a_private_server_journal_injects_nothing(C, tmp_path):
    p = C.VOICE_CALLS_DIR / "vc_relay1.json"
    p.write_text(json.dumps({"call_id": "vc_relay1", "status": "live", "turns": [{"role": "user", "text": FAKE}]}))
    C._PRIVATE.mark("vc_relay1", "app")
    assert C._finalize_journal_file(p) is True
    assert C._injected == [] and _sweep(tmp_path) == []


def test_a_private_calls_turns_are_never_journaled(C, tmp_path):
    p = C.VOICE_CALLS_DIR / "vc_live2.json"
    p.write_text(json.dumps({"call_id": "vc_live2", "status": "live", "turns": []}))
    C._journal_append("vc_live2", "user", "hello")
    C._PRIVATE.mark("vc_live2", "tool")
    C._journal_append("vc_live2", "user", FAKE)
    assert [t["text"] for t in json.loads(p.read_text())["turns"]] == ["hello"]


def test_a_relay_call_that_turns_private_loses_its_thread_lines_and_writes_no_more(C, tmp_path, monkeypatch):
    store = ThreadStore(tmp_path / "calls-threads.db")
    ct = CT.CallThreads(store, skip=lambda cid: C._call_private(cid))
    monkeypatch.setattr(C, "_CALL_THREADS", ct)
    monkeypatch.setattr(C, "_THREADS", store)
    store.append_message("th1", "user", "an older typed line", mode="")     # before the call: stays
    ct.bind("relay-c1", "th1")
    ct.observe("relay-c1", {"type": "user_transcript", "text": f"mark it away, {FAKE}"})
    assert _sweep(tmp_path)                                                  # the control: it landed
    turn = C._voice_turn("relay-c1", "fleet", "web")
    C._go_private(turn, "tool")
    ct.observe("relay-c1", {"type": "user_transcript", "text": f"again {FAKE}"})
    ct.end("relay-c1")
    assert _sweep(tmp_path) == []
    assert [m["content"] for m in store.history("th1")] == ["an older typed line"]
    assert ps.call_marked([ps.journal_id("relay-c1")])                      # the other processes are told


def test_a_private_calls_uplink_is_never_tapped_and_its_tap_file_goes(tmp_path, monkeypatch):
    monkeypatch.setattr(SR, "ORCHESTRA_DIR", tmp_path)
    monkeypatch.setenv(ps.MARKER_ENV, str(tmp_path / "private-calls.json"))
    SR._uplink_tap("conv-t1", b"\x01\x02" * 100)
    assert SR._tap_path("conv-t1").exists()
    ps.mark_calls([ps.journal_id("conv-t1")], "app")
    SR._TAP_CHECKED.clear()
    assert SR._private_tap_block("conv-t1") is True and not SR._tap_path("conv-t1").exists()
    SR._TAP_CHECKED.clear()
    assert SR._private_tap_block("conv-other") is False


def test_a_gpt_live_call_from_inside_progress_logs_and_journals_no_words(C, tmp_path):
    from services.arturo.relay_live_bridge import RelayLiveSession
    SR._TAP_CHECKED.clear()
    plain = "conv-plain-relay"
    C._openai_journal(plain, "user", f"control {FAKE}")
    assert _sweep(tmp_path)                                          # the control: an ordinary call journals words
    for p in C.VOICE_CALLS_DIR.iterdir():
        p.unlink()
    s = RelayLiveSession(None, "http://127.0.0.1:1/ptt/stream", {})
    s._note_page(json.dumps({"route": "/progress/checkin", "app": "progress", "resource_id": "chk_1"}))
    for _ in range(200):                                             # written off the event loop
        if ps.call_marked([s.cid]):
            break
        time.sleep(0.01)
    assert ps.call_marked([s.cid]) and ps.call_marked([ps.journal_id(s.cid)])     # the gateway told the others
    assert s.headers.get("X-Arturo-Private") == "1"                  # and every audio post says so
    C._openai_journal(s.cid, "user", FAKE)                           # a turn GPT-Live answered itself
    C._openai_journal(s.cid, "arturo", f"Noted: {FAKE}")
    assert SR.said(s.cid, FAKE) == "[private]"
    C.log.info(f"relay {s.cid}: OPENAI-NONDELEGATED user={SR.said(s.cid, FAKE)}")
    assert _sweep(tmp_path) == []
    assert list(C.VOICE_CALLS_DIR.iterdir()) == []                  # no journal was even created


def test_a_relay_call_private_in_this_process_only_is_private_to_the_relay_logs(C, tmp_path):
    SR._TAP_CHECKED.clear()
    C._PRIVATE.mark("relay-local", "tool")
    assert SR.said("relay-local", FAKE) == "[private]"
    SR._TAP_CHECKED.clear()
    assert SR.said("relay-ordinary", FAKE) == repr(FAKE[:60])


def test_a_relay_call_that_turns_private_mid_way_loses_every_shared_line_it_wrote(C, tmp_path, monkeypatch):
    import sqlite3
    db = tmp_path / "semantic-memory.db"
    with sqlite3.connect(db) as c:
        c.execute("CREATE TABLE queries_log (query_text TEXT)")
        c.execute("INSERT INTO queries_log VALUES (?)", (f"first {FAKE}",))
        c.execute("INSERT INTO queries_log VALUES (?)", ("someone else asked this",))
    monkeypatch.setattr(C, "_semantic_db_path", lambda: db)
    store = ThreadStore(tmp_path / "calls-threads.db")
    ct = CT.CallThreads(store, skip=lambda cid: C._call_private(cid))
    monkeypatch.setattr(C, "_CALL_THREADS", ct)
    monkeypatch.setattr(C, "_THREADS", store)
    ct.bind("relay-m1", "th-m1")
    C._TEXT_HISTORY.append("th-m1", "user", f"first {FAKE}")
    t1 = C._voice_turn("relay-m1", "fleet", "iphone")             # a phone call: no thread stamp on shared lines
    tok = C._TEAM_TURN.set(t1)
    try:
        msgs = [{"role": "user", "content": f"first {FAKE}"}, {"role": "assistant", "content": "ok"}]
        C.capture_mid_call_turns(msgs)
        C._log_voice_turn(f"first {FAKE}", "ok", [], [], "stop")
    finally:
        C._TEAM_TURN.reset(tok)
    hits = _sweep(tmp_path)                                       # the control: what an ordinary turn writes
    assert {"unified-conversation.jsonl", "voice-call-trace.jsonl", "voice-live-call.json",
            "semantic-memory.db"} <= {h.rsplit("/", 1)[-1] for h in hits}, hits
    t2 = C._voice_turn("relay-m1", "fleet", "iphone")
    t2["user_texts"] = [f"first {FAKE}", "now mark direction away"]
    C._go_private(t2, "tool")
    assert _sweep(tmp_path) == []
    assert not C._TEXT_HISTORY.get("th-m1")                      # the cached copy goes with the thread lines
    with sqlite3.connect(db) as c:
        assert [r[0] for r in c.execute("SELECT query_text FROM queries_log")] == ["someone else asked this"]


def _post_call(C, monkeypatch, tmp_path, conv):
    from services.arturo import postcall_auth
    import requests
    monkeypatch.setattr(postcall_auth, "check", lambda raw, header: (True, None))
    monkeypatch.setattr(C, "secrets", {"ELEVENLABS_API_KEY": "k"})
    monkeypatch.setattr(C, "VOICE_TRANSCRIPTS_DIR", tmp_path / "voice-transcripts-arturo")
    monkeypatch.setattr(C, "VOICE_MEMORY_FILE", tmp_path / "voice-memory.json")
    body = {"transcript": [{"role": "user", "message": FAKE}, {"role": "agent", "message": "Noted."}]}
    monkeypatch.setattr(requests, "get", lambda *a, **k: NS(status_code=200, json=lambda: body))
    with C.app.test_client() as c:
        return c.post("/webhook/post-call", json={"conversation_id": conv})


def test_the_elevenlabs_post_call_of_a_call_that_went_private_saves_no_transcript(C, tmp_path, monkeypatch):
    assert _post_call(C, monkeypatch, tmp_path, "el_plain1").status_code == 200
    assert _sweep(tmp_path)                                          # the control: an ordinary call is saved
    for p in (tmp_path / "voice-transcripts-arturo").iterdir():
        p.unlink()
    (tmp_path / "voice-memory.json").unlink()
    turn = C._voice_turn("relay-el1", "fleet", "iphone")
    turn["vendor_conv_id"] = "el_priv1"                              # the ElevenLabs id of this call
    C._go_private(turn, "tool")
    monkeypatch.setattr(C, "_PRIVATE", ps.Registry())                # another process (or a restart): the marker
    assert _post_call(C, monkeypatch, tmp_path, "el_priv1").status_code == 200
    assert _sweep(tmp_path) == []


def test_call_threads_check_privacy_only_for_lines_it_would_write(tmp_path):
    checked = []
    ct = CT.CallThreads(ThreadStore(tmp_path / "t.db"), skip=lambda cid: checked.append(cid) or False)
    ct.bind("relay-p1", "th-p1")
    for ev in ({"type": "audio", "audio": "AAAA"}, {"type": "agent_response", "text": ""}, {"type": "ping"}):
        ct.observe("relay-p1", ev)
    assert checked == []
    ct.observe("relay-p1", {"type": "user_transcript", "text": "hello"})
    assert checked == ["relay-p1"]


def _unreadable(tmp_path):
    """A marker that cannot be read now (reading it raises an OSError, like EMFILE); rmdir() makes it readable."""
    marker = tmp_path / "arturo" / "private-calls.json"
    marker.mkdir(parents=True)
    return marker


def _recovered(tmp_path, since):
    """A marker that was corrupt and set aside at `since` (what recover_corrupt writes)."""
    marker = tmp_path / "arturo" / "private-calls.json"
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(json.dumps({ps.RECOVERED_KEY: {"since": since, "why": "corrupt"}}))
    return marker


def test_an_unreadable_marker_holds_an_ordinary_journal_and_never_strips_it(C, tmp_path):
    from services.arturo import inject_retry
    marker = _unreadable(tmp_path)
    p = _client_journal(C, "conv-held")
    C.finalize_from_client(conv_id="conv-held")
    d = json.loads(p.read_text())
    assert FAKE in p.read_text() and C._injected == [] and "summary" not in d and d.get("private_hold") is True
    assert not inject_retry.should_attempt(d, time.time())           # the sweeper leaves it
    monkey_enabled = C._GM_INJECT_ENABLED
    C._GM_INJECT_ENABLED = True
    try:
        assert C._attempt_gm_inject(p) is False and C._injected == []
    finally:
        C._GM_INJECT_ENABLED = monkey_enabled
    assert C._redrive_private_holds() == {p.stem: "held"}             # still unknown: still held
    marker.rmdir()                                                   # readable again: an ordinary call
    assert C._redrive_private_holds() == {p.stem: "ordinary"}
    d = json.loads(p.read_text())
    assert FAKE in p.read_text() and "summary" in d and "private_hold" not in d   # finalized as usual now


def test_a_held_journal_that_reads_private_later_is_reduced(C, tmp_path):
    marker = _unreadable(tmp_path)
    p = _client_journal(C, "conv-held2")
    C.finalize_from_client(conv_id="conv-held2")
    marker.rmdir()
    ps.mark_calls([ps.journal_id("conv-held2")], "app")
    assert C._redrive_private_holds() == {p.stem: "private"}
    assert FAKE not in p.read_text() and C._injected == []


def test_an_unreadable_marker_never_makes_a_typed_conversation_private_for_good(C, tmp_path):
    marker = _unreadable(tmp_path)
    code, _ = C.text_turn(f"blip {FAKE}", "ord1", principal="fleet")
    assert code == 200 and not C._PRIVATE.has("ord1") and marker.is_dir()   # nothing marked
    marker.rmdir()
    C.text_turn(f"after {FAKE}", "ord1", principal="fleet")
    assert "threads.db" in " ".join(_sweep(tmp_path))                # ordinary again: recorded


def test_the_post_call_webhook_asks_for_a_retry_while_privacy_is_unknown(C, tmp_path, monkeypatch):
    marker = _unreadable(tmp_path)
    assert _post_call(C, monkeypatch, tmp_path, "el_any1").status_code == 503
    assert _sweep(tmp_path) == []


def test_a_gpt_live_call_made_private_by_a_frame_alone_loses_its_thread_lines_at_hang_up(C, tmp_path, monkeypatch):
    store = ThreadStore(tmp_path / "calls-threads.db")
    monkeypatch.setattr(C, "_THREADS", store)
    ended = []
    relay = NS(buffer=NS(put=lambda cid, ev: None), end=lambda cid: ended.append(cid), _el_map={"el_x9": "relay-g1"})
    C._wire_call_threads(relay)
    C._CALL_THREADS.bind("relay-g1", "th-g1")
    C._TEXT_HISTORY.append("th-g1", "user", f"before {FAKE}")
    relay.buffer.put("relay-g1", {"type": "user_transcript", "text": f"before {FAKE}"})
    assert _sweep(tmp_path)                                          # the control: the line landed
    ps.mark_calls(["relay-g1", ps.journal_id("relay-g1")], "app")    # what the gateway bridge writes on the frame
    relay.end("relay-g1")
    assert ended == ["relay-g1"] and _sweep(tmp_path) == [] and not C._TEXT_HISTORY.get("th-g1")
    assert ps.call_marked(["el_x9"])                                 # ElevenLabs' later post finds it private


def test_a_call_that_hangs_up_while_privacy_is_unknown_is_purged_once_it_reads_private(C, tmp_path, monkeypatch):
    store = ThreadStore(tmp_path / "calls-threads.db")
    monkeypatch.setattr(C, "_THREADS", store)
    relay = NS(buffer=NS(put=lambda cid, ev: None), end=lambda cid: None, _el_map={})
    C._wire_call_threads(relay)
    C._CALL_THREADS.bind("relay-u1", "th-u1")
    relay.buffer.put("relay-u1", {"type": "user_transcript", "text": f"before {FAKE}"})
    marker = _unreadable(tmp_path)
    relay.end("relay-u1")
    assert _sweep(tmp_path)                                          # unknown: nothing removed yet
    C._redrive_pending_purges()
    assert _sweep(tmp_path)                                          # still unknown: still kept
    marker.rmdir()
    ps.mark_calls(["relay-u1"], "app")
    C._redrive_pending_purges()
    assert _sweep(tmp_path) == []


def test_a_private_call_keeps_no_words_in_memory_after_hang_up(C, tmp_path, monkeypatch):
    relay = NS(buffer=NS(put=lambda cid, ev: None), end=lambda cid: None, _el_map={})
    monkeypatch.setattr(C, "_THREADS", ThreadStore(tmp_path / "t.db"))
    C._wire_call_threads(relay)
    C._PURGED_CALLS["relay-k1"] = [FAKE]
    ps.mark_calls(["relay-k1"], "app")
    relay.end("relay-k1")
    assert "relay-k1" not in C._PURGED_CALLS
    assert C._PENDING_PURGES["relay-k1"]["recall_at"] > time.time()  # one more recall-row pass, then gone
    C._redrive_pending_purges(now=time.time() + C.PENDING_PURGE_RECALL_S + 1)
    assert "relay-k1" not in C._PENDING_PURGES


def test_a_corrupt_marker_never_leaves_ordinary_turns_or_posts_unknown(C, tmp_path, monkeypatch):
    marker = tmp_path / "arturo" / "private-calls.json"
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text("{broken")                                     # nothing marks a call after this
    p = _client_journal(C, "conv-before")                            # started before the repair
    code, body = C.text_turn(f"typed {FAKE}", "ord-c1", principal="fleet")
    assert code == 200 and "private" not in body and "private_unknown" not in body
    assert "threads.db" in " ".join(_sweep(tmp_path))                # stored like any turn
    assert _post_call(C, monkeypatch, tmp_path, "el_any_c").status_code == 200
    assert ps.RECOVERED_KEY in json.loads(marker.read_text())
    C.finalize_from_client(conv_id="conv-before")
    assert json.loads(p.read_text()).get("private_hold") is True and C._injected == []   # may have been private


def test_a_recovery_never_holds_a_journal_some_finalize_already_finished(C, tmp_path):
    _recovered(tmp_path, time.time())
    done = []
    for conv, extra in (("conv-inj", {"gm_injected": True, "merged_server": "s1"}),
                        ("conv-off", {"gm_injected": False, "merged_server": None, "summary": "x"}),
                        ("conv-gave", {"gm_inject_gaveup": True})):
        p = _client_journal(C, conv)
        d = json.loads(p.read_text())
        d.update(extra)
        if conv == "conv-off":
            d["merged_server"] = "s2"                                 # finalized while gm inject was switched off
        p.write_text(json.dumps(d))
        done.append(p)
    shard = C.VOICE_CALLS_DIR / "vc_server1.json"
    shard.write_text(json.dumps({"call_id": "vc_server1", "status": "ended", "started_at": time.time() - 99,
                                 "turns": [{"role": "user", "text": FAKE}]}))
    done.append(shard)
    C._finalize_stale_calls(now=time.time() + 10 ** 6, idle_secs=0)
    for p in done:
        assert "private_hold" not in json.loads(p.read_text()), p.name
    assert C._redrive_private_holds() == {} and C._injected == []


def test_a_hold_past_the_marker_keep_ends_with_nothing_sent(C, tmp_path):
    from services.arturo import inject_retry
    now = time.time()
    p = _client_journal(C, "conv-exp")
    d = json.loads(p.read_text())
    d["started_at"] = now - ps.MARKER_KEEP_S - 100
    p.write_text(json.dumps(d))
    _recovered(tmp_path, now - 10)
    C.finalize_from_client(conv_id="conv-exp")
    assert json.loads(p.read_text()).get("private_hold") is True
    _recovered(tmp_path, now - ps.MARKER_KEEP_S - 10)                # the keep runs out with nothing known
    assert C._redrive_private_holds() == {p.stem: "suppressed"}
    d = json.loads(p.read_text())
    assert d["status"] == "ended" and d["gm_inject_suppressed"] and "private_hold" not in d and "summary" not in d
    assert C._injected == [] and _sweep(tmp_path) == [f"voice-calls/{p.name}"]   # only its own journal keeps words
    assert not inject_retry.should_attempt(d, time.time())
    C._GM_INJECT_ENABLED, was = True, C._GM_INJECT_ENABLED
    try:
        assert C._attempt_gm_inject(p) is False and C._injected == []
        assert C.finalize_from_client(conv_id="conv-exp") is True and C._injected == []   # a late post too
    finally:
        C._GM_INJECT_ENABLED = was


@pytest.mark.parametrize("state", ["private", "unknown"])
def test_the_inject_sweeper_asks_the_marker_before_sending_an_unstamped_journal(C, tmp_path, state):
    p = _client_journal(C, f"conv-n4{state}")                        # the gateway wrote it; no finalize ran yet
    if state == "private":
        ps.mark_calls([ps.journal_id(f"conv-n4{state}")], "app")
    else:
        _unreadable(tmp_path)
    C._GM_INJECT_ENABLED, was = True, C._GM_INJECT_ENABLED
    try:
        assert C._attempt_gm_inject(p) is False and C._injected == []
    finally:
        C._GM_INJECT_ENABLED = was
    d = json.loads(p.read_text())
    assert (FAKE not in p.read_text() and d["private"] is True) if state == "private" else d["private_hold"] is True


def test_an_unknown_typed_turn_says_private_unknown_never_private(C, tmp_path):
    marker = _unreadable(tmp_path)
    code, body = C.text_turn(f"blip {FAKE}", "ord-n6", principal="fleet")
    assert code == 200 and body.get("private_unknown") is True and "private" not in body
    marker.rmdir()


def test_a_marker_that_is_not_utf8_never_lets_the_sweeper_send(C, tmp_path):
    marker = tmp_path / "arturo" / "private-calls.json"
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_bytes(b"\xff\xfe{")
    p = _client_journal(C, "conv-utf")                               # unstamped, started before the repair
    C._GM_INJECT_ENABLED, was = True, C._GM_INJECT_ENABLED
    try:
        assert C._attempt_gm_inject(p) is False and C._injected == []
    finally:
        C._GM_INJECT_ENABLED = was
    assert json.loads(p.read_text()).get("private_hold") is True


def test_the_inject_sweeper_fails_closed_when_the_privacy_check_raises(C, tmp_path, monkeypatch):
    p = _client_journal(C, "conv-raise")
    monkeypatch.setattr(C, "_call_state", lambda *a, **k: (_ for _ in ()).throw(ValueError("boom")))
    C._GM_INJECT_ENABLED, was = True, C._GM_INJECT_ENABLED
    try:
        assert C._attempt_gm_inject(p) is False and C._injected == []
    finally:
        C._GM_INJECT_ENABLED = was


def test_a_held_journal_some_other_path_finished_loses_its_hold(C, tmp_path):
    _recovered(tmp_path, time.time())
    p = _client_journal(C, "conv-fin")
    C.finalize_from_client(conv_id="conv-fin")
    d = json.loads(p.read_text())
    assert d["private_hold"] is True
    d["gm_injected"] = True                                          # the gateway's fallback sent it
    p.write_text(json.dumps(d))
    assert C._redrive_private_holds() == {p.stem: "finished"}
    assert "private_hold" not in json.loads(p.read_text()) and C._injected == []


def test_a_held_journal_finished_elsewhere_that_reads_private_is_reduced(C, tmp_path):
    _recovered(tmp_path, time.time())
    p = _client_journal(C, "conv-fp")
    C.finalize_from_client(conv_id="conv-fp")
    d = json.loads(p.read_text())
    d["gm_injected"] = True
    p.write_text(json.dumps(d))
    ps.mark_calls([ps.journal_id("conv-fp")], "app")
    assert C._redrive_private_holds() == {p.stem: "private"}
    assert FAKE not in p.read_text()


def test_a_held_journal_that_reads_ordinary_is_finalized_only_by_the_redrive(C, tmp_path, monkeypatch):
    p = _client_journal(C, "conv-gh")
    d = json.loads(p.read_text())
    d["private_hold"] = True                                         # the gateway held it (unknown at call-ended)
    p.write_text(json.dumps(d))
    runs = []
    orig = C._settle_for_finalize
    monkeypatch.setattr(C, "_settle_for_finalize", lambda **k: runs.append(1) or orig(**k))
    assert C.finalize_from_client(conv_id="conv-gh") is True and runs == []          # held: no merge, no card
    assert json.loads(p.read_text()).get("private_hold") is True
    assert C._redrive_private_holds() == {p.stem: "ordinary"} and runs == [1]        # one finalize


def test_a_private_calls_screen_sidecar_goes_with_its_words(C, tmp_path):
    p = _client_journal(C, "conv-sc")
    side = p.with_suffix(".surface.jsonl")
    side.write_text(json.dumps({"ts": 1.0, "device": "iphone", "focused": "progress", "stack": ["/progress"]}) + "\n")
    ps.mark_calls([ps.journal_id("conv-sc")], "app")
    assert C.finalize_from_client(conv_id="conv-sc") is True and not side.exists()


def test_a_private_journal_without_turns_keeps_its_turn_count(C, tmp_path):
    cid = ps.journal_id("conv-tc")
    p = C.VOICE_CALLS_DIR / f"{cid}.json"
    p.write_text(json.dumps({"call_id": cid, "conv_id": "conv-tc", "source": "client", "status": "ended",
                             "started_at": time.time() - 60, "turn_count": 7, "received_at": time.time(),
                             "private": True}))
    C.finalize_from_client(conv_id="conv-tc")
    d = json.loads(p.read_text())
    assert d["turn_count"] == 7 and "received_at" in d
