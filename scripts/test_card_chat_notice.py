"""A resolved card tells the chat it was answered from (gm ROUTE msg_3d3b0243; scripts/card_chat_notice.py).

  N1  the module: chat_seat shape, a mention is an ASSISTANT text block inside the window, the author is never
      told, each seat once, an unregistered chat is ignored, the notice never carries a value.
  N2  the REAL gateway app: POST /secret-submit and POST /approval-answers with chat_seat send that seat one
      notice row (msg_store, scratch db); a seat that showed the id in its chat gets one too; nothing without
      either; nothing on a refused submit.
"""
import asyncio
import json
import os
import sqlite3
import sys
import time
from datetime import datetime, timezone

import pytest
from aiohttp.test_utils import TestClient, TestServer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import card_chat_notice as CN  # noqa: E402
import scripts.watch_gateway as G  # noqa: E402
import secret_store as ss  # noqa: E402
from approval_schema import ApprovalStore  # noqa: E402
from questionnaire_schema import QuestionnaireStore  # noqa: E402

SENTINEL = "SENTINEL-c4a7e1-do-not-notice"
SCRIPTS = os.path.dirname(os.path.abspath(__file__))
NOW = 1_800_000_000.0


def _iso(t):
    return datetime.fromtimestamp(t, timezone.utc).isoformat().replace("+00:00", "Z")


def _assistant(text, t):
    return {"type": "assistant", "timestamp": _iso(t), "message": {"content": [{"type": "text", "text": text}]}}


def _write(path, *entries):
    """A transcript whose mtime is its newest entry (the scan skips a file not written inside the window)."""
    path.write_text("".join(json.dumps(e) + "\n" for e in entries))
    stamps = [datetime.fromisoformat(e["timestamp"].replace("Z", "+00:00")).timestamp()
              for e in entries if isinstance(e, dict) and "timestamp" in e]
    if stamps:
        os.utime(path, (max(stamps), max(stamps)))
    return path


# ---- N1: the module ---------------------------------------------------------------------------------------

def test_chat_seat_takes_only_a_seat_shaped_string():
    assert CN.chat_seat({"chat_seat": "gm"}) == "gm"
    assert CN.chat_seat({"chat_seat": "pm-intentmagic"}) == "pm-intentmagic"
    for bad in (None, "", " gm", "gm;rm", "a" * 65, 7, ["gm"], "../gm"):
        assert CN.chat_seat({"chat_seat": bad}) is None, bad
    assert CN.chat_seat({}) is None and CN.chat_seat(None) is None and CN.chat_seat([]) is None


def test_a_mention_is_the_seats_own_words_inside_the_window(tmp_path):
    cid, since = "apr_abc123", NOW - 3600
    assert CN.transcript_mentions(_write(tmp_path / "a.jsonl", _assistant(f"Card {cid} is up", NOW)), cid, since)
    # too old
    assert not CN.transcript_mentions(_write(tmp_path / "b.jsonl", _assistant(cid, since - 1)), cid, since)
    # mail it received, a tool's output, its own tool call: not the seat showing the card
    received = {"type": "user", "timestamp": _iso(NOW), "message": {"content": f"[MSG from x] card {cid}"}}
    tool_out = {"type": "user", "timestamp": _iso(NOW),
                "message": {"content": [{"type": "tool_result", "content": cid}]}}
    tool_in = {"type": "assistant", "timestamp": _iso(NOW),
               "message": {"content": [{"type": "tool_use", "input": {"command": f"approval.py get {cid}"}}]}}
    assert not CN.transcript_mentions(_write(tmp_path / "c.jsonl", received, tool_out, tool_in), cid, since)
    # only the whole id: a longer id that starts with it is another card
    assert not CN.transcript_mentions(_write(tmp_path / "d.jsonl", _assistant("apr_zzz", NOW)), cid, since)
    assert not CN.transcript_mentions(_write(tmp_path / "d2.jsonl", _assistant(cid + "9 and x" + cid + "_2", NOW)),
                                      cid, since)
    assert CN.transcript_mentions(_write(tmp_path / "d3.jsonl", _assistant(f"({cid}).", NOW)), cid, since)
    assert not CN.transcript_mentions(tmp_path / "missing.jsonl", cid, since)
    (tmp_path / "e.jsonl").write_text("not json " + cid + "\n")
    assert not CN.transcript_mentions(tmp_path / "e.jsonl", cid, since)


def test_the_scan_reads_from_the_end_and_stops_at_the_window(tmp_path, monkeypatch):
    cid, since = "apr_end1", NOW - 3600
    old = [_assistant(f"filler {i}", since - 100 + i) for i in range(50)]
    # a mention BEFORE the window, then entries inside it: the scan stops at the first old entry, so not found
    assert not CN.transcript_mentions(_write(tmp_path / "a.jsonl", _assistant(cid, since - 500), *old,
                                             _assistant("new", NOW)), cid, since)
    # the stop is the first old entry of ANY kind, read cheaply (no parse): what lies before it is never read
    assert not CN.transcript_mentions(_write(tmp_path / "a2.jsonl", _assistant(cid, NOW), _assistant("x", since - 1),
                                             _assistant("new", NOW)), cid, since)
    # a mention inside the window behind many newer lines, read in tiny blocks: found
    monkeypatch.setattr(CN, "READ_BLOCK", 64)
    newer = [_assistant(f"later {i}", NOW + i) for i in range(200)]
    assert CN.transcript_mentions(_write(tmp_path / "b.jsonl", *old, _assistant(f"see {cid}", NOW), *newer), cid,
                                  since)
    # a file not written since the window opened is never opened
    p = _write(tmp_path / "c.jsonl", _assistant(cid, NOW))
    os.utime(p, (since - 10, since - 10))
    assert not CN.transcript_mentions(p, cid, since)


def _metas():
    return {"gm": ("gm", {}), "seat-a": ("seat-a", {}), "pm-x": ("pm-x-g7", {}),
            "old": ("old-seat", {"status": "retired"})}


def test_recipients_chat_first_then_surfaced_author_never_each_once(tmp_path):
    cid = "apr_r1"
    paths = {"pm-x": _write(tmp_path / "pmx.jsonl", _assistant(cid, NOW)),
             "gm": _write(tmp_path / "gm.jsonl", _assistant(cid, NOW)),
             "old": _write(tmp_path / "old.jsonl", _assistant(cid, NOW)),
             "seat-a": _write(tmp_path / "a.jsonl", _assistant(cid, NOW))}
    find = lambda s, m: paths.get(s)  # noqa: E731
    got = CN.recipients(cid, "seat-a-g3", "gm", _metas(), find, now=NOW)
    # gm once (chat wins over its own mention), pm-x by mention, the author (any generation) and a retired seat not
    assert got == [("gm", True), ("pm-x-g7", False)]
    # an unregistered chat is ignored, not mailed
    assert CN.recipients(cid, "seat-a", "nobody", {"gm": ("gm", {})}, lambda s, m: None, now=NOW) == []
    # the chat IS the author: nothing (the author's resume already told it)
    assert CN.recipients(cid, "gm", "gm", {"gm": ("gm", {})}, lambda s, m: None, now=NOW) == []
    # chat_seat may be the seat ROOT (the app strips the generation): it resolves to the live seat's agent
    metas = {**_metas(), "ops-pane": ("ops-g2", {})}
    assert CN.recipients(cid, "seat-a", "ops", metas, lambda s, m: None, now=NOW) == [("ops-g2", True)]
    # a retired seat's session or root is not a chat to tell
    assert CN.recipients(cid, "seat-a", "old", _metas(), lambda s, m: None, now=NOW) == []
    assert CN.recipients(cid, "seat-a", "old-seat", _metas(), lambda s, m: None, now=NOW) == []
    # a parked (stopped) seat, or one whose tmux session is down, is not told
    metas = {**_metas(), "zz": ("zz", {"status": "stopped"})}
    assert CN.recipients(cid, "seat-a", "zz", metas, lambda s, m: None, now=NOW) == []
    assert CN.recipients(cid, "seat-a", "gm", _metas(), find, now=NOW, live_sessions={"pm-x"}) == [("pm-x-g7", False)]
    # a lookup that throws skips that seat only
    def boom(s, m):
        if s == "gm":
            raise OSError("x")
        return paths.get(s)
    assert CN.recipients(cid, "seat-a", None, _metas(), boom, now=NOW) == [("pm-x-g7", False)]


def test_the_notice_never_carries_a_value():
    assert CN.notice_text("apr_1", name="POCKET_API_KEY", from_chat=True) == \
        "[CARD RESOLVED apr_1] stored as POCKET_API_KEY, submitted from your chat"
    assert CN.notice_text("apr_1", answer="Merge it", from_chat=False) == \
        "[CARD RESOLVED apr_1] answered: Merge it, you showed this card in your chat"
    assert CN.notice_text("apr_1", answer=SENTINEL, written=True) == \
        "[CARD RESOLVED apr_1] answered with a written answer, you showed this card in your chat"
    assert CN.notice_text("apr_1", answer="x" * 200).endswith("x" * CN.ANSWER_MAX + "..., you showed this card "
                                                              "in your chat")


def test_notify_sends_each_and_survives_a_failed_send(tmp_path):
    out = []

    def send(to, subject, body):
        if to == "gm":
            raise RuntimeError("bus down")
        out.append((to, body))
    paths = {"pm-x": _write(tmp_path / "pmx.jsonl", _assistant("apr_n", NOW))}
    got = CN.notify("apr_n", "seat-a", "gm", _metas(), lambda s, m: paths.get(s), send, name="K", now=NOW)
    assert got == [("gm", False), ("pm-x-g7", True)]
    assert out == [("pm-x-g7", "[CARD RESOLVED apr_n] stored as K, you showed this card in your chat")]


# ---- N2: the real gateway ---------------------------------------------------------------------------------

FLEET = {"id": "legacy", "label": "fleet", "scopes": ["*"]}
BUS_SCHEMA = """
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
"""

_WRAPPER = """
import sys
sys.path.insert(0, {scripts!r})
import secret_store as ss
ss._resume = lambda card_id, store: None
sys.exit(ss.main(sys.argv[1:]))
"""


@pytest.fixture
def gw(monkeypatch, tmp_path):
    data = tmp_path / "data"
    (data / "state").mkdir(parents=True)
    monkeypatch.setenv("ORCHESTRA_DIR", str(data))
    monkeypatch.delenv("ORCH_DIR", raising=False)
    monkeypatch.setenv("APPROVAL_DDL_ARMED", "all")
    monkeypatch.setenv("NTFY_TOKEN_FILE", str(tmp_path / "no-such-token"))
    bus = tmp_path / "bus.db"
    con = sqlite3.connect(str(bus))
    con.executescript(BUS_SCHEMA)
    con.close()
    monkeypatch.setenv("MSG_DB_PATH", str(bus))
    monkeypatch.setenv("MSG_STORE_NO_KICK", "1")
    from msg_store import MessageStore
    MessageStore(db_path=str(bus)).migrate()
    monkeypatch.setattr(G, "_held_store", lambda: MessageStore(db_path=str(bus)))
    (data / "registry.json").write_text(json.dumps({"agents": {
        "gm": {"tmux_session": "gm", "status": "active"},
        "seat-a": {"tmux_session": "seat-a", "status": "active"},
        "pm-x": {"tmux_session": "pm-x", "status": "active"},
        "ops-g4": {"tmux_session": "ops-pane", "status": "active"}}}))
    monkeypatch.setattr(G, "ORCH_DIR", data)
    transcripts = {}
    monkeypatch.setattr(G, "_seat_transcript_path", lambda session, meta=None: transcripts.get(session))
    wrapper = tmp_path / "store_wrapper.py"
    wrapper.write_text(_WRAPPER.format(scripts=SCRIPTS))
    monkeypatch.setattr(G, "SECRET_STORE_SCRIPT", str(wrapper), raising=False)
    monkeypatch.setattr(G, "resolve_principal", lambda request: FLEET)
    monkeypatch.setattr(G, "_perm_pseudo_rows", lambda: [])
    monkeypatch.setattr(G, "_tmux_session_names", lambda: [])
    monkeypatch.setattr(G, "CARD_NOTICE_UNDER_PYTEST", True)
    monkeypatch.setattr(G.approval_resume, "fire_resume", lambda row, store, **k: None)
    qdb = str(tmp_path / "qnr.db")
    qstore = QuestionnaireStore(db_path=qdb)
    qstore.migrate()
    monkeypatch.setattr(G, "QuestionnaireStore", lambda: QuestionnaireStore(db_path=qdb))
    monkeypatch.setattr(G.questionnaire_resume, "deliver", lambda row, store: None)
    store = ApprovalStore()
    store.migrate()
    return {"store": store, "qstore": qstore, "bus": bus, "transcripts": transcripts, "tmp": tmp_path}


def _post(path, body):
    async def go():
        async with TestClient(TestServer(G.build_app())) as c:
            r = await c.post(path, headers={"Authorization": "Bearer fleet",
                                            "X-Client-Capabilities": "secret_form"}, data=json.dumps(body))
            return r.status, await r.json()
    out = asyncio.run(go())
    G._card_notice_wait()               # the notice jobs run on their own pool, after the reply
    return out


def _notices(gw):
    if not gw["bus"].exists():
        return []
    con = sqlite3.connect(gw["bus"])
    return [(to, body) for to, body in con.execute(
        "SELECT to_agent, body FROM messages WHERE from_agent='watch-gateway' AND type='notice' ORDER BY rowid")]


def _form(gw):
    return ss.request(seat="seat-a", name="POCKET_API_KEY", kind="api_key", label="Pocket key", purpose="p",
                      store=gw["store"])


def test_a_secure_form_submitted_from_a_chat_tells_that_chat(gw):
    rid = _form(gw)
    st, body = _post("/secret-submit", {"card_id": rid, "fields": {"value": SENTINEL}, "chat_seat": "gm"})
    assert st == 200 and body["status"] == "stored"
    assert _notices(gw) == [("gm", f"[CARD RESOLVED {rid}] stored as POCKET_API_KEY, submitted from your chat")]
    assert SENTINEL not in json.dumps(_notices(gw))


def test_a_seat_that_showed_the_card_is_told_too(gw):
    rid = _form(gw)
    gw["transcripts"]["pm-x"] = _write(gw["tmp"] / "pmx.jsonl", _assistant(f"Your form: {rid}", time.time() - 60))
    gw["transcripts"]["seat-a"] = _write(gw["tmp"] / "a.jsonl", _assistant(rid, time.time() - 60))   # the author
    st, _ = _post("/secret-submit", {"card_id": rid, "fields": {"value": SENTINEL}, "chat_seat": "gm"})
    assert st == 200
    assert _notices(gw) == [
        ("gm", f"[CARD RESOLVED {rid}] stored as POCKET_API_KEY, submitted from your chat"),
        ("pm-x", f"[CARD RESOLVED {rid}] stored as POCKET_API_KEY, you showed this card in your chat")]


def test_no_chat_and_no_mention_sends_nothing_and_a_refused_submit_sends_nothing(gw):
    rid = _form(gw)
    st, _ = _post("/secret-submit", {"card_id": rid, "fields": {"wrong": SENTINEL}, "chat_seat": "gm"})
    assert st != 200 and _notices(gw) == []
    st, _ = _post("/secret-submit", {"card_id": rid, "fields": {"value": SENTINEL}})
    assert st == 200 and _notices(gw) == []


def test_an_answered_card_tells_its_chat_with_the_option_never_free_text(gw):
    rid = gw["store"].create(from_agent="seat-a", question="Merge #1?", worker_kind="pane",
                              options=["Merge", "Hold"], op_key="k1")
    st, body = _post("/approval-answers", {"id": rid, "answer": "Merge", "chat_seat": "gm"})
    assert st == 200 and body["applied"] is True, body
    assert _notices(gw) == [("gm", f"[CARD RESOLVED {rid}] answered: Merge, submitted from your chat")]
    rid2 = gw["store"].create(from_agent="seat-a", question="Anything?", worker_kind="pane",
                               options=["Yes", "No"], op_key="k2")
    st, body = _post("/approval-answers", {"id": rid2, "answer": SENTINEL, "chat_seat": "gm"})
    assert st == 200 and body.get("applied") is True, body
    assert _notices(gw)[-1] == ("gm", f"[CARD RESOLVED {rid2}] answered with a written answer, "
                                      "submitted from your chat")
    assert SENTINEL not in json.dumps(_notices(gw))


def test_the_seat_root_works_as_chat_seat(gw):
    rid = _form(gw)
    st, _ = _post("/secret-submit", {"card_id": rid, "fields": {"value": SENTINEL}, "chat_seat": "ops"})
    assert st == 200
    assert _notices(gw) == [("ops-g4", f"[CARD RESOLVED {rid}] stored as POCKET_API_KEY, submitted from your chat")]


def test_a_submitted_questionnaire_tells_its_chat_never_the_answers(gw):
    qid = gw["qstore"].create(from_agent="seat-a", title="Pick", questions=[
        {"prompt": "Which?", "kind": "menu", "menu": {"options": [{"n": "1", "label": SENTINEL}]}}])
    st, body = _post(f"/questionnaires/{qid}/submit", {"answers": {"1": {"option_n": "1"}}, "chat_seat": "gm"})
    assert st == 200 and body.get("applied") is True, body
    assert _notices(gw) == [("gm", f"[CARD RESOLVED {qid}] answered, submitted from your chat")]


def test_a_second_answer_or_a_snooze_sends_nothing_more(gw):
    rid = gw["store"].create(from_agent="seat-a", question="Again?", worker_kind="pane", options=["Go", "Stop"],
                             op_key="k3")
    assert _post("/approval-answers", {"id": rid, "answer": "Go", "chat_seat": "gm"})[0] == 200
    st, body = _post("/approval-answers", {"id": rid, "answer": "Stop", "chat_seat": "gm"})
    assert body.get("applied") is False, body
    assert len(_notices(gw)) == 1


def test_an_option_with_free_text_is_only_a_written_answer_and_a_mention_counts(gw):
    rid = gw["store"].create(from_agent="seat-a", question="Ship?", worker_kind="pane", options=["Merge", "Hold"],
                             op_key="k4")
    gw["transcripts"]["pm-x"] = _write(gw["tmp"] / "pmx2.jsonl", _assistant(f"card {rid}", time.time() - 60))
    st, body = _post("/approval-answers", {"id": rid, "answer": "Merge", "text": SENTINEL})
    assert st == 200 and body["applied"] is True, body
    assert _notices(gw) == [("pm-x", f"[CARD RESOLVED {rid}] answered with a written answer, you showed this card "
                                     "in your chat")]


def test_a_menu_cards_option_is_named(gw):
    menu = {"options": [{"n": "1", "label": "Yes, proceed"}, {"n": "2", "label": "No"}]}
    rid = gw["store"].create(from_agent="seat-a", question="Proceed?", worker_kind="pane", kind="menu",
                             menu=json.dumps(menu), op_key="k5")
    row = G._card_option_labels(dict(gw["store"].get(rid)))
    assert "Yes, proceed" in row
    G._card_chat_notice_job(rid, "gm", answer="Yes, proceed")
    assert _notices(gw)[-1] == ("gm", f"[CARD RESOLVED {rid}] answered: Yes, proceed, submitted from your chat")


def test_a_failing_notice_never_changes_the_answer(gw, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError(SENTINEL)
    monkeypatch.setattr(G, "_resolve_sess_meta", boom)
    rid = _form(gw)
    st, body = _post("/secret-submit", {"card_id": rid, "fields": {"value": SENTINEL}, "chat_seat": "gm"})
    assert st == 200 and body["status"] == "stored"
    rid2 = gw["store"].create(from_agent="seat-a", question="Q?", worker_kind="pane", options=["A", "B"],
                              op_key="k6")
    st, body = _post("/approval-answers", {"id": rid2, "answer": "A", "chat_seat": "gm"})
    assert st == 200 and body == {"ok": True, "applied": True, "id": rid2, "snoozed": None}, body
    assert _notices(gw) == []
    # and the scheduler itself failing (no pool) is caught too
    monkeypatch.setattr(G, "_card_notice", None)
    rid3 = gw["store"].create(from_agent="seat-a", question="Q3?", worker_kind="pane", options=["A", "B"],
                              op_key="k7")
    monkeypatch.setattr(G, "_card_notice_wait", lambda timeout=30.0: None)
    st, body = _post("/approval-answers", {"id": rid3, "answer": "A", "chat_seat": "gm"})
    assert st == 200 and body["applied"] is True, body


def test_off_under_pytest_unless_a_test_turns_it_on(gw, monkeypatch):
    monkeypatch.setattr(G, "CARD_NOTICE_UNDER_PYTEST", False)
    rid = _form(gw)
    assert _post("/secret-submit", {"card_id": rid, "fields": {"value": "v"}, "chat_seat": "gm"})[0] == 200
    assert _notices(gw) == []
