"""gm's answer to a question a voice call asked lands in that call's chat thread, once (gm_answers.py).

Shaw's call native-35592a853127 (2026-11-26): three questions went to gm, gm answered one after the hang-up, the reply
sat in msg_store addressed to `arturo` with nothing reading it, and the chat never showed it.
"""
import json
import sqlite3

import pytest

from msg_store import MessageStore
from services.arturo import gm_answers
from services.arturo.thread_store import ThreadStore

CALL = "native-35592a853127"
THREAD = "web_ypc88hel"


@pytest.fixture
def store(tmp_path):
    db = tmp_path / "tasks.db"
    conn = sqlite3.connect(str(db))
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS messages (
            id TEXT PRIMARY KEY, conversation_id TEXT, task_id TEXT, parent_id TEXT,
            type TEXT NOT NULL, from_agent TEXT NOT NULL, to_agent TEXT NOT NULL,
            subject TEXT, body TEXT, priority TEXT NOT NULL DEFAULT 'medium',
            source TEXT DEFAULT 'system', status TEXT NOT NULL DEFAULT 'pending',
            retry_count INTEGER NOT NULL DEFAULT 0, max_retries INTEGER NOT NULL DEFAULT 5,
            metadata TEXT, created_at TEXT NOT NULL DEFAULT (datetime('now')),
            attempted_at TEXT, delivered_at TEXT, acknowledged_at TEXT, archived_at TEXT, error TEXT
        );
        CREATE TABLE IF NOT EXISTS conversations (
            id TEXT PRIMARY KEY, subject TEXT, participants TEXT, task_id TEXT,
            created_at TEXT NOT NULL DEFAULT (datetime('now')),
            updated_at TEXT NOT NULL DEFAULT (datetime('now'))
        );
    """)
    conn.close()
    ms = MessageStore(db_path=str(db))
    ms.migrate()
    return ms


@pytest.fixture
def threads(tmp_path):
    t = ThreadStore(tmp_path / "threads.db")
    t.record_turn(THREAD, "hello", "hi", principal="fleet")
    return t


def ask(store, thread=THREAD, call=CALL, principal="fleet", question="why is there latency between turns?"):
    """What gm_command sends (arturo-proxy.py _ask_brain), then gm's msg_store reply to it."""
    mid = store.send(from_agent="arturo", to_agent="gm", type="task", priority="high",
                     subject=f"[voice thread {thread} call {call}] {question}", body="relay",
                     metadata={"voice_call": call, "thread_id": thread, "principal": principal})
    return mid


def answer(store, mid, body="Latency confirmed from the call record: 10-40 s of dead air after long turns."):
    return store.reply(mid, body=body)


def rows(threads, thread=THREAD):
    return [t for t in threads.get_thread(thread)["turns"] if (t.get("meta") or {}).get("kind") == "gm_answer"]


def sweep(store, threads, live=()):
    return gm_answers.post_gm_answers(store, threads, live_calls=lambda: set(live))


def test_a_late_gm_answer_lands_in_the_calls_thread_and_is_acked(store, threads):
    rid = answer(store, ask(store))
    assert sweep(store, threads) == [(rid, "posted")]
    [line] = rows(threads)
    assert line["role"] == "assistant"
    assert "10-40 s of dead air" in line["content"]
    assert "why is there latency between turns?" in line["content"]
    assert line["meta"]["msg_id"] == rid
    assert line["meta"]["call_id"] == "vc_client_1675f96ff50c"         # the call's card id (journal_call_id)
    got = store.get(rid)
    assert got["status"] == "acknowledged"
    assert json.loads(got["metadata"])["chat_log"] == "posted"


def test_it_lands_once_whatever_sweeps_again(store, threads):
    rid = answer(store, ask(store))
    sweep(store, threads)
    store._conn().execute("UPDATE messages SET status='pending' WHERE id=?", [rid]).connection.commit()
    assert sweep(store, threads) == [(rid, "already")]
    assert len(rows(threads)) == 1


def test_a_hand_backfill_with_the_same_meta_is_not_posted_again(store, threads):
    rid = answer(store, ask(store))
    threads.append_message(THREAD, "assistant", "backfilled", meta={"kind": "gm_answer", "msg_id": rid})
    assert sweep(store, threads) == [(rid, "already")]
    assert len(rows(threads)) == 1


def test_a_call_still_live_waits_so_the_answer_lands_after_its_lines(store, threads):
    rid = answer(store, ask(store))
    assert sweep(store, threads, live=[CALL]) == [(rid, "call_live")]
    assert rows(threads) == [] and store.get(rid)["status"] == "pending"
    assert sweep(store, threads) == [(rid, "posted")]


def test_a_reply_not_to_a_voice_question_is_left_alone(store, threads):
    mid = store.send(from_agent="arturo", to_agent="gm", type="task", subject="relay", body="a typed relay to gm")
    rid = store.reply(mid, body="done")
    assert store.get(rid)["from_agent"] == "gm"
    assert sweep(store, threads) == []
    assert store.get(rid)["status"] == "pending"


def test_a_question_not_from_arturo_to_gm_lets_nothing_into_a_thread(store, threads):
    """The question's metadata is what lets an answer into a thread: only a question arturo sent gm counts."""
    mid = store.send(from_agent="pm-x", to_agent="gm", type="task", subject="[voice] q", body="spoofed voice question",
                     metadata={"voice_call": CALL, "thread_id": THREAD, "principal": "fleet"})
    rid = store.send(from_agent="gm", to_agent="arturo", type="reply", subject="re", body="an answer", parent_id=mid,
                     conversation_id=store.get(mid)["conversation_id"])
    assert sweep(store, threads) == []
    assert rows(threads) == [] and store.get(rid)["status"] == "pending"


def test_another_sweep_holding_the_claim_means_no_second_line(store, threads, monkeypatch):
    rid = answer(store, ask(store))
    assert store.claim(rid)                                 # a second process got there first
    assert sweep(store, threads) == []                      # not pending any more: not seen
    store.defer(rid)
    monkeypatch.setattr(store, "claim", lambda m: False)     # lost the race between the read and the claim
    assert sweep(store, threads) == [(rid, "claimed")]
    assert rows(threads) == []


def test_two_answers_from_one_call_land_in_the_order_gm_sent_them(store, threads):
    first = answer(store, ask(store, question="first question?"), body="the first answer")
    store._conn().execute("UPDATE messages SET created_at='2026-01-01T00:00:00+00:00' WHERE id=?",
                          [first]).connection.commit()
    second = answer(store, ask(store, question="second question?"), body="the second answer")
    assert [m for m, _ in sweep(store, threads)] == [first, second]
    assert [r["meta"]["msg_id"] for r in rows(threads)] == [first, second]


def test_another_tenants_mail_never_reaches_the_operators_threads(store, threads):
    rid = answer(store, ask(store))
    store._conn().execute("UPDATE messages SET tenant_id='acme' WHERE id=?", [rid]).connection.commit()
    assert sweep(store, threads) == []
    assert rows(threads) == []


def test_a_thread_with_no_row_yet_is_started_by_the_answer_as_the_callers(store, threads):
    rid = answer(store, ask(store, thread="web_new1", principal="device:phone-1"))
    assert sweep(store, threads) == [(rid, "posted")]
    assert threads.started_by("web_new1") == "device:phone-1"
    assert len(rows(threads, "web_new1")) == 1


def test_a_tag_that_is_not_a_thread_is_acked_with_no_line(store, threads):
    rid = answer(store, ask(store, thread="gm chat"))
    assert sweep(store, threads) == [(rid, "no_thread")]
    assert rows(threads) == [] and store.get(rid)["status"] == "acknowledged"


def test_a_thread_the_caller_did_not_start_gets_no_line(store, threads):
    threads.record_turn("web_other", "mine", "ok", principal="device:phone-1")
    rid = answer(store, ask(store, thread="web_other", principal="device:phone-2"))
    assert sweep(store, threads) == [(rid, "not_owner")]
    assert rows(threads, "web_other") == []


def test_the_threads_own_starter_gets_the_line(store, threads):
    threads.record_turn("web_dev", "mine", "ok", principal="device:phone-1")
    rid = answer(store, ask(store, thread="web_dev", principal="device:phone-1"))
    assert sweep(store, threads) == [(rid, "posted")]


def test_a_question_without_its_caller_is_left_pending_and_written_nowhere(store, threads):
    """Sent before the question said who asked: no thread is known to be theirs, and it is not acked away either."""
    mid = store.send(from_agent="arturo", to_agent="gm", type="task", subject=f"[voice thread {THREAD}] q",
                     body="a question with no caller on it", metadata={"voice_call": CALL, "thread_id": THREAD})
    rid = answer(store, mid)
    assert sweep(store, threads) == [(rid, "no_principal")]
    assert rows(threads) == [] and store.get(rid)["status"] == "pending"


def test_secret_shapes_in_the_answer_are_blanked(store, threads):
    rid = answer(store, ask(store), body="the key is sk-ant-api03-" + "a" * 40 + " ok")
    sweep(store, threads)
    [line] = rows(threads)
    assert "a" * 40 not in line["content"] and "[redacted]" in line["content"]
    assert rid


def test_a_failed_write_leaves_the_reply_for_the_next_sweep(store, threads, monkeypatch):
    rid = answer(store, ask(store))
    monkeypatch.setattr(threads, "append_message", lambda *a, **k: None)
    assert sweep(store, threads) == [(rid, "post_failed")]
    assert store.get(rid)["status"] == "pending"


def test_a_crash_after_the_claim_puts_the_reply_back(store, threads, monkeypatch):
    rid = answer(store, ask(store))
    monkeypatch.setattr(threads, "has_meta", lambda *a, **k: 1 / 0)
    assert sweep(store, threads) == [(rid, "error")]
    assert store.get(rid)["status"] == "pending"


def test_many_other_replies_to_arturo_never_hide_gms(store, threads):
    for i in range(60):                                      # older, as urgent, from other seats, never acked by us
        m = store.send(from_agent="arturo", to_agent=f"pm-{i}", type="task", priority="high", subject="s",
                       body=f"spawn number {i} now")
        store.reply(m, body=f"done number {i}")
    rid = answer(store, ask(store))
    assert sweep(store, threads) == [(rid, "posted")]


def test_only_gms_replies_are_read(store, threads):
    mid = ask(store)
    rid = store.send(from_agent="pm-x", to_agent="arturo", type="reply", subject="re", body="not gm", parent_id=mid)
    assert sweep(store, threads) == []
    assert store.get(rid)["status"] == "pending"


def test_gm_command_tags_its_question_with_the_caller(P, monkeypatch):
    """The sweep's owner check needs who asked: _ask_brain puts the turn's principal in the message metadata."""
    import sys
    import types
    sent = []

    class _S:
        def send(self, **kw):
            sent.append(kw)
            return "msg_q1"

        def get(self, mid):
            return {"id": mid, "conversation_id": None}

    monkeypatch.setitem(sys.modules, "msg_store", types.SimpleNamespace(MessageStore=_S))
    P._GM_ASKED.clear()
    monkeypatch.setattr(P, "_gm_ask_now", lambda: 0.0)
    P._as_turn({"principal": "fleet", "voice": True, "conversation_id": CALL, "thread_id": THREAD},
               P.execute_tool, "gm_command", {"prompt": "q?"})
    meta = dict(sent[0]["metadata"])
    assert len(meta.pop("ask_token")) == 8                         # the token its answer carries back
    assert meta == {"voice_call": CALL, "thread_id": THREAD, "principal": "fleet"}


from services.arturo.test_text_turn_brain import P  # noqa: E402,F401 — the shared proxy fixture


def test_the_native_service_sweeps_and_a_live_call_waits(store, threads, tmp_path):
    """The native service owns the sweep: its own threads.db, its live calls, the injected message store."""
    from services.arturo.native import server as srv
    s = srv.NativeServer(tmp_path / "native", executor=object(), usage_store=object())
    s._thread_store, s.msg_store_factory = threads, lambda: store
    rid = answer(store, ask(store))
    s.calls[CALL] = object()                               # the call that asked is still up
    assert s.sweep_gm_answers() == [(rid, "proxy_waiting")]   # not promised: gm_command speaks it, not the sweep
    del s.calls[CALL]
    assert s.sweep_gm_answers() == [(rid, "posted")]
    assert len(rows(threads)) == 1


def test_the_sweep_runs_with_the_service_and_can_be_switched_off(tmp_path, monkeypatch):
    import asyncio
    from services.arturo.native import server as srv
    s = srv.NativeServer(tmp_path / "native", executor=object(), usage_store=object())
    ran = []
    monkeypatch.setattr(s, "sweep_gm_answers", lambda: ran.append(1) or [])

    async def life(flag):
        monkeypatch.setenv(srv.GM_ANSWERS_FLAG, flag)
        ctx = s._gm_answers_loop(None)
        await ctx.__anext__()
        await asyncio.sleep(0.05)
        with pytest.raises(StopAsyncIteration):
            await ctx.__anext__()

    asyncio.run(life("1"))
    assert ran == [1]
    asyncio.run(life("0"))
    assert ran == [1]
    assert srv.NativeServer.app(s).cleanup_ctx[-1] == s._gm_answers_loop


# ---- a late gm answer while the call is still up is SPOKEN in the call, once (call 2026-12-15: gm answered 40 s after
# the question, 15 s past gm_command's wait, and the call kept saying "still checking" for 8 minutes) --------------

def promised(store, qid):
    """What gm_command does when its wait gives up and it says the promise."""
    store.stamp_metadata(qid, promised=True)
    return qid


def live_sweep(store, threads, spoken, live=(CALL,), notify=None, ok=True):
    return gm_answers.post_gm_answers(
        store, threads, live_calls=lambda: set(live), notify_no_thread=notify,
        speak_live=lambda call, principal, mid, text: spoken.append((call, principal, mid, text)) or ok)


def test_a_late_answer_while_the_call_is_up_is_spoken_once_and_still_lands_in_the_thread_after(store, threads):
    spoken = []
    rid = answer(store, promised(store, ask(store)))
    assert live_sweep(store, threads, spoken) == [(rid, "spoken_live")]
    assert spoken == [(CALL, "fleet", rid, "Latency confirmed from the call record: 10-40 s of dead air after long turns.")]
    assert live_sweep(store, threads, spoken) == [(rid, "call_live")]      # never twice
    assert len(spoken) == 1 and store.get(rid)["status"] == "pending"
    assert sweep(store, threads) == [(rid, "posted")]                      # the thread record after the call
    assert len(rows(threads)) == 1


def test_a_question_gm_command_did_not_give_up_on_is_never_spoken_by_the_sweep(store, threads):
    # still waiting, or it returned gm's reply itself ("gm says:"): either way that reply has its speaker already
    spoken = []
    rid = answer(store, ask(store))
    assert live_sweep(store, threads, spoken) == [(rid, "proxy_waiting")]
    assert spoken == []


def test_a_note_that_could_not_be_queued_is_not_marked_spoken(store, threads):
    spoken = []
    rid = answer(store, promised(store, ask(store)))
    assert live_sweep(store, threads, spoken, ok=False) == [(rid, "call_live")]
    assert "spoken_in_call" not in json.loads(store.get(rid)["metadata"] or "{}")


def test_a_call_with_no_thread_gets_the_answer_by_the_after_call_notice(store, threads):
    sent, spoken = [], []
    rid = answer(store, ask(store, thread=""))
    assert live_sweep(store, threads, spoken, live=(), notify=lambda line: sent.append(line) or True) == \
        [(rid, "no_thread_notified")]
    assert len(sent) == 1 and "10-40 s of dead air" in sent[0] and "why is there latency" in sent[0]
    assert store.get(rid)["status"] == "acknowledged"


def test_a_no_thread_answer_queued_in_the_call_still_gets_the_notice(store, threads):
    # queued is not heard: the caller may hang up before the note goes (codex r1); a repeat beats a loss
    sent, spoken = [], []
    rid = answer(store, ask(store, thread=""))
    store.stamp_metadata(rid, spoken_in_call=True)
    assert live_sweep(store, threads, spoken, live=(), notify=lambda line: sent.append(line) or True) == \
        [(rid, "no_thread_notified")]
    assert len(sent) == 1


def test_a_tag_that_is_not_a_thread_gets_no_notice(store, threads):
    sent, spoken = [], []
    rid = answer(store, ask(store, thread="gm chat"))
    assert live_sweep(store, threads, spoken, live=(), notify=lambda line: sent.append(line) or True) == \
        [(rid, "no_thread")]
    assert sent == []


def test_a_notice_goes_at_most_once_even_if_the_ack_fails(store, threads, monkeypatch):
    sent, spoken = [], []
    rid = answer(store, ask(store, thread=""))
    real_ack = store.acknowledge
    monkeypatch.setattr(store, "acknowledge", lambda mid: (_ for _ in ()).throw(RuntimeError("db locked")))
    live_sweep(store, threads, spoken, live=(), notify=lambda line: sent.append(line) or True)
    monkeypatch.setattr(store, "acknowledge", real_ack)
    store._conn().execute("UPDATE messages SET status='pending' WHERE id=?", [rid]).connection.commit()
    live_sweep(store, threads, spoken, live=(), notify=lambda line: sent.append(line) or True)
    assert len(sent) == 1


def test_a_notice_cut_off_mid_send_is_reported_unknown_never_delivered_or_resent(store, threads):
    sent, spoken = [], []
    rid = answer(store, ask(store, thread=""))
    store.stamp_metadata(rid, notified="sending")                          # the state a stop mid-send leaves
    assert live_sweep(store, threads, spoken, live=(), notify=lambda line: sent.append(line) or True) == \
        [(rid, "notice_unknown")]
    assert sent == [] and json.loads(store.get(rid)["metadata"])["chat_log"] == "notice_unknown"


def test_a_sent_notice_is_marked_sent(store, threads):
    sent, spoken = [], []
    rid = answer(store, ask(store, thread=""))
    live_sweep(store, threads, spoken, live=(), notify=lambda line: sent.append(line) or True)
    assert json.loads(store.get(rid)["metadata"])["notified"] == "sent"


def test_a_no_thread_notice_goes_only_to_the_operators_own_call(store, threads):
    sent, spoken = [], []
    rid = answer(store, ask(store, thread="", principal="owner:dev9"))
    assert live_sweep(store, threads, spoken, live=(), notify=lambda line: sent.append(line) or True) == \
        [(rid, "no_thread")]
    assert sent == []


def _native(store, threads, tmp_path):
    from services.arturo.native import server as srv
    s = srv.NativeServer(tmp_path / "native", executor=object(), usage_store=object())
    s._thread_store, s.msg_store_factory = threads, lambda: store
    return s


class _Call:
    _ended = False

    def __init__(self, principal="fleet", queued=True):
        import types
        self.binding, self.late, self.queued = types.SimpleNamespace(principal=principal), [], queued

    def _late(self, call_id, name, ok, text):
        self.late.append((call_id, name, ok, text))
        return self.queued


def test_the_native_service_speaks_a_late_answer_into_the_live_call(store, threads, tmp_path):
    s = _native(store, threads, tmp_path)
    rid = answer(store, promised(store, ask(store)))
    s.calls[CALL] = c = _Call()
    assert s.sweep_gm_answers() == [(rid, "spoken_live")]
    assert c.late == [(f"gm:{rid}", "gm_command", True,
                       "Latency confirmed from the call record: 10-40 s of dead air after long turns.")]
    assert s.sweep_gm_answers() == [(rid, "call_live")] and len(c.late) == 1


def test_a_live_call_of_another_caller_never_hears_it(store, threads, tmp_path):
    s = _native(store, threads, tmp_path)
    rid = answer(store, promised(store, ask(store)))
    s.calls[CALL] = c = _Call(principal="owner:dev9")
    assert s.sweep_gm_answers() == [(rid, "call_live")] and c.late == []


def test_the_native_service_does_not_mark_a_note_it_could_not_queue(store, threads, tmp_path):
    s = _native(store, threads, tmp_path)
    rid = answer(store, promised(store, ask(store)))
    s.calls[CALL] = _Call(queued=False)
    assert s.sweep_gm_answers() == [(rid, "call_live")]


class _AskStore:
    def __init__(self, replies, fail=False):
        self.replies, self.fail, self.stamped = replies, fail, []

    def send(self, **kw):
        return "msg_q1"

    def get(self, mid):
        return {"id": mid, "conversation_id": "conv1"}

    def thread(self, conv):
        return [{"id": "msg_q1", "from_agent": "arturo", "body": "q"}] + self.replies

    def stamp_metadata(self, mid, **kw):
        if self.fail:
            raise RuntimeError("database is locked")
        self.stamped.append((mid, kw))


def _gm_command(P, monkeypatch, st):
    import sys
    import types
    monkeypatch.setitem(sys.modules, "msg_store", types.SimpleNamespace(MessageStore=lambda: st))
    P._GM_ASKED.clear()
    clock = {"t": 0.0}
    monkeypatch.setattr(P, "_gm_ask_now", lambda: clock["t"])
    monkeypatch.setattr(P, "_gm_ask_sleep", lambda s: clock.__setitem__("t", clock["t"] + s))
    return P._as_turn({"principal": "fleet", "voice": True, "conversation_id": CALL, "thread_id": THREAD},
                      P.execute_tool, "gm_command", {"prompt": "q?"})


def test_gm_command_that_answers_itself_never_marks_the_question_promised(P, monkeypatch):
    st = _AskStore([{"id": "msg_r1", "from_agent": "gm", "body": "It is the backend."}])
    out = _gm_command(P, monkeypatch, st)
    assert out.startswith("gm says:") and ("msg_q1", {"promised": True}) not in st.stamped
    assert st.stamped == [("msg_r1", {"spoken_in_call": True})]      # said here: the native sweep never says it again


def test_gm_command_that_gives_up_marks_the_question_promised(P, monkeypatch):
    st = _AskStore([])
    out = _gm_command(P, monkeypatch, st)
    assert out.startswith("gm has it") and st.stamped == [("msg_q1", {"promised": True})]


def test_gm_command_that_cannot_mark_promised_still_says_the_promise(P, monkeypatch):
    out = _gm_command(P, monkeypatch, _AskStore([], fail=True))
    assert out.startswith("gm has it")


# ---- a banner-style reply (msg_store send --type reply --subject 're: ...'): no parent, a NEW conversation. Shaw's call
# native-769adde9596d (2027-01-02): gm answered both questions in 21 s and 65 s, both replies sat pending, and the call
# said "gm hasn't replied" three times. The reply is matched to the question by its "re: [voice ...]" subject. ----------

LIVE_CALL = "native-769adde9596d"
Q1 = f"[voice call {LIVE_CALL}] Please search the agent registry for a project manager seat for Morgan"
Q2 = f"[voice call {LIVE_CALL}] Check the agent registry specifically for the exact project-manager se"


def ask_live(store, subject):
    """gm_command's question as that call sent it: no thread, the fleet asking."""
    return store.send(from_agent="arturo", to_agent="gm", type="task", priority="high", subject=subject, body="relay",
                      metadata={"voice_call": LIVE_CALL, "thread_id": "", "principal": "fleet"})


def banner_reply(store, subject, body):
    """What gm sent: a fresh `send`, so parent_id None and its own conversation."""
    return store.send(from_agent="gm", to_agent="arturo", type="reply", priority="high", subject=subject, body=body)


def test_a_banner_reply_with_no_link_is_still_matched_to_its_question_by_subject(store):
    q1 = ask_live(store, Q1)
    r1 = banner_reply(store, "re: " + Q1[:95], "No pm seat for Morgan is registered.")   # gm's subject: shorter
    q2 = ask_live(store, Q2)
    r2 = banner_reply(store, "re: " + Q2 + "at name pm-mcbjj", "pm-mcbjj: not registered, no session.")  # longer
    assert store.get(r1)["parent_id"] is None and store.get(r1)["conversation_id"] != store.get(q1)["conversation_id"]
    assert gm_answers._question_of(store, store.get(r1), "gm", "arturo")["id"] == q1
    assert gm_answers._question_of(store, store.get(r2), "gm", "arturo")["id"] == q2
    assert gm_answers.reply_for(store, q1)["id"] == r1
    assert gm_answers.reply_for(store, q2)["id"] == r2


def test_a_late_banner_reply_while_the_call_is_up_is_spoken(store, threads):
    q = promised(store, ask_live(store, Q1))                 # gm_command's 25 s wait gave up: the promise was said
    r = banner_reply(store, "re: " + Q1, "No pm seat for Morgan is registered.")
    spoken = []
    assert live_sweep(store, threads, spoken, live=(LIVE_CALL,)) == [(r, "spoken_live")]
    assert spoken == [(LIVE_CALL, "fleet", r, "No pm seat for Morgan is registered.")]


def test_a_reply_about_another_call_or_another_question_is_never_matched(store):
    q = ask_live(store, Q1)
    other = banner_reply(store, "re: [voice call native-000000000000] Please search the agent registry", "Nothing for that call.")
    wrong = banner_reply(store, f"re: [voice call {LIVE_CALL}] Something else entirely", "A different answer.")
    plain = banner_reply(store, "re: Please search the agent registry", "No voice tag here.")           # no voice tag
    for r in (other, wrong, plain):
        assert gm_answers._question_of(store, store.get(r), "gm", "arturo") is None
    assert gm_answers.reply_for(store, q) is None


class _RealStore:
    """The real store, as gm_command sees it, with gm's banner reply landing after `after` polls."""
    def __init__(self, store, subject_of_reply, after=10):
        self.s, self.subject, self.after, self.polls = store, subject_of_reply, after, 0

    def __getattr__(self, k):
        return getattr(self.s, k)

    def thread(self, conv, limit=None):
        self.polls += 1
        if self.polls == self.after:
            q = self.s.query(from_agent="arturo", to_agent="gm", limit=1)[0]
            banner_reply(self.s, "re: " + q["subject"], "No pm seat for Morgan is registered.")
        return self.s.thread(conv, limit)


def test_gm_command_speaks_a_banner_reply_that_lands_inside_its_wait(P, monkeypatch, store):
    out = _gm_command(P, monkeypatch, _RealStore(store, None, after=10))
    assert out.startswith("gm says:") and "No pm seat for Morgan" in out


def test_gm_command_that_gives_up_names_the_question_it_checked(P, monkeypatch, store):
    out = _gm_command(P, monkeypatch, _RealStore(store, None, after=10 ** 6))
    qid = store.query(from_agent="arturo", to_agent="gm", limit=1)[0]["id"]
    assert out.startswith("gm has it") and qid in out


def test_asking_again_after_the_wait_returns_the_reply_that_landed_since(P, monkeypatch, store):
    st = _RealStore(store, None, after=10 ** 6)
    assert _gm_command(P, monkeypatch, st).startswith("gm has it")
    q = store.query(from_agent="arturo", to_agent="gm", limit=1)[0]
    banner_reply(store, "re: " + q["subject"], "No pm seat for Morgan is registered.")
    again = P._as_turn({"principal": "fleet", "voice": True, "conversation_id": CALL, "thread_id": THREAD},
                       P.execute_tool, "gm_command", {"prompt": "q?"})
    assert again.startswith("gm says:") and "No pm seat for Morgan" in again


def test_a_reply_subject_that_fits_two_questions_is_matched_to_neither(store):
    # codex r1: "re: ... Please check" fits both questions; the newest must not win by default
    a = ask_live(store, f"[voice call {LIVE_CALL}] Please check the backend status")
    b = ask_live(store, f"[voice call {LIVE_CALL}] Please check the frontend status")
    r = banner_reply(store, f"re: [voice call {LIVE_CALL}] Please check the", "The backend is fine.")
    assert gm_answers._question_of(store, store.get(r), "gm", "arturo") is None
    assert gm_answers.reply_for(store, a) is None and gm_answers.reply_for(store, b) is None
    exact = banner_reply(store, f"re: [voice call {LIVE_CALL}] Please check the backend status", "Backend fine.")
    assert gm_answers._question_of(store, store.get(exact), "gm", "arturo")["id"] == a


def test_a_linked_reply_answers_only_the_question_it_is_linked_to(store):
    # codex r1: a reply linked to an older question must not be handed to a newer one its subject also fits
    old = ask_live(store, f"[voice call {LIVE_CALL}] Check backend status")
    new_subject = f"[voice call {LIVE_CALL}] Check backend status and the frontend too"
    new = ask_live(store, new_subject)
    r = banner_reply(store, "re: " + new_subject, "Backend fine.")     # its subject names only the newer question...
    conn = store._conn()
    conn.execute("UPDATE messages SET parent_id = ? WHERE id = ?", [old, r])   # ...but it is linked to the older one
    conn.commit()
    conn.close()
    assert gm_answers.reply_for(store, new) is None
    assert gm_answers.reply_for(store, old)["id"] == r


def test_only_one_of_gm_command_and_the_sweep_speaks_a_reply(P, monkeypatch, store, threads):
    # codex r1: the sweep spoke it (the wait had given up); asking again must not present it as new
    st = _RealStore(store, None, after=10 ** 6)
    assert _gm_command(P, monkeypatch, st).startswith("gm has it")
    q = store.query(from_agent="arturo", to_agent="gm", limit=1)[0]
    r = banner_reply(store, "re: " + q["subject"], "No pm seat for Morgan is registered.")
    spoken = []
    assert live_sweep(store, threads, spoken, live=(CALL,)) == [(r, "spoken_live")]
    again = P._as_turn({"principal": "fleet", "voice": True, "conversation_id": CALL, "thread_id": THREAD},
                       P.execute_tool, "gm_command", {"prompt": "q?"})
    assert "already" in again.split("\n", 1)[0] and "No pm seat for Morgan" in again
    assert gm_answers.take_spoken(store, r) is False                   # taken once, by the sweep


def test_take_spoken_is_true_exactly_once(store):
    q = ask_live(store, Q1)
    r = banner_reply(store, "re: " + Q1, "Answer.")
    assert [gm_answers.take_spoken(store, r) for _ in range(3)] == [True, False, False]


@pytest.mark.parametrize("raw", ["null", "[]", "not json", ""])
def test_take_spoken_holds_for_any_stored_metadata_shape(store, raw):
    # codex r2: 'null' / '[]' made the JSON1 update report success twice
    r = banner_reply(store, "re: " + Q1, "Answer.")
    conn = store._conn()
    conn.execute("UPDATE messages SET metadata = ? WHERE id = ?", [raw, r])
    conn.commit()
    conn.close()
    assert [gm_answers.take_spoken(store, r) for _ in range(2)] == [True, False]


def test_take_spoken_has_one_winner_across_threads(store):
    import threading
    r = banner_reply(store, "re: " + Q1, "Answer.")
    wins, go = [], threading.Barrier(8)

    def race():
        go.wait()
        wins.append(gm_answers.take_spoken(store, r))
    ts = [threading.Thread(target=race) for _ in range(8)]
    [t.start() for t in ts]
    [t.join(10) for t in ts]
    assert wins.count(True) == 1 and len(wins) == 8


# ---- Shaw's acceptance (gm msg_5c4ad012, 2027-01-02): the request carries a token its answer brings back, the match
# is on the link or that token, never on recency, and the answer is pushed into the live call for its whole life. ----

def ask_tokened(store, words, tok):
    """gm_command's question with its ask token in the tag and the metadata."""
    return store.send(from_agent="arturo", to_agent="gm", type="task", priority="high",
                      subject=f"[voice call {LIVE_CALL} ask {tok}] {words}", body="relay",
                      metadata={"voice_call": LIVE_CALL, "thread_id": "", "principal": "fleet", "ask_token": tok})


def test_acceptance_1_a_late_answer_is_pushed_into_the_call_while_the_caller_talks_about_else(store, threads):
    q = promised(store, ask_tokened(store, "Is pm-example registered?", "a1b2c3d4"))   # the 25 s wait gave up
    # 40 s later, the caller has moved on; gm's answer keeps only the tag (no question words at all)
    r = banner_reply(store, f"re: [voice call {LIVE_CALL} ask a1b2c3d4]", "pm-example: not registered.")
    spoken = []
    assert live_sweep(store, threads, spoken, live=(LIVE_CALL,)) == [(r, "spoken_live")]
    assert spoken[0][2:] == (r, "pm-example: not registered.")


def test_acceptance_2_an_unrelated_gm_message_landing_first_is_not_the_answer(store, threads):
    q = promised(store, ask_tokened(store, "Is pm-example registered?", "a1b2c3d4"))
    noise = banner_reply(store, f"re: [voice call {LIVE_CALL} ask 99999999] Is pm-example registered?", "Other ask.")
    chat = store.send(from_agent="gm", to_agent="arturo", type="reply", priority="high", subject="status",
                      body="Unrelated gm note.")
    spoken = []
    assert live_sweep(store, threads, spoken, live=(LIVE_CALL,)) == []
    assert gm_answers.reply_for(store, q) is None
    assert gm_answers._question_of(store, store.get(noise), "gm", "arturo") is None   # wrong token: never by words


def test_acceptance_3_two_outstanding_requests_each_get_their_own_answer(store, threads):
    q1 = promised(store, ask_tokened(store, "Check the backend status", "aaaa1111"))
    q2 = promised(store, ask_tokened(store, "Check the backend status again", "bbbb2222"))
    r2 = banner_reply(store, f"re: [voice call {LIVE_CALL} ask bbbb2222] Check the backend", "Second answer.")
    r1 = banner_reply(store, f"re: [voice call {LIVE_CALL} ask aaaa1111] Check the backend", "First answer.")
    assert gm_answers.reply_for(store, q1)["id"] == r1 and gm_answers.reply_for(store, q2)["id"] == r2
    spoken = []
    live_sweep(store, threads, spoken, live=(LIVE_CALL,))
    assert sorted((s[2], s[3]) for s in spoken) == sorted([(r1, "First answer."), (r2, "Second answer.")])


def test_gm_command_puts_an_ask_token_in_the_subject_and_the_metadata(P, monkeypatch, store):
    _gm_command(P, monkeypatch, _RealStore(store, None, after=10 ** 6))
    q = store.query(from_agent="arturo", to_agent="gm", limit=1)[0]
    tok = json.loads(q["metadata"])["ask_token"]
    assert len(tok) >= 8 and f" ask {tok}]" in q["subject"] and f"ask {tok}" in q["body"]
