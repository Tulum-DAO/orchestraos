"""approval.py repush: push the SAME card again, in place, with a new title (gm msg_ac992165).

Consumer: overdue obligation reminders (intake-dev, postcall-dev). The ruling: an overdue obligation re-pushes
the card it already has ("still open: <what>"), never a second card. So repush:
- keeps the row (same id, so the APNs collapse id is the same and the banner is replaced, not duplicated);
- sets the new title (the `question` column, the banner body) and makes an answered card pending again, clearing
  the answer and every resume stamp so the next answer resumes the author like a first one;
- keeps the history: the earlier answer and the earlier title go on a REPUSHED line in the summary;
- is author-only, and refuses cards it must not touch (resume in flight, retired, menu, gate, headless,
  superseded, ledger-settled);
- pushes once per (card, seq): a retry with the same seq never pushes twice.

Hermetic: tmp tasks.db + registry beside it, tmp HOME, tmp outward ledger, ntfy fenced, notify stubbed.
"""
import json
import os
import sqlite3
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import pytest  # noqa: E402

from approval_schema import ApprovalStore  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
NO_NTFY = "/nonexistent/ntfy-token-for-tests"
LIVE_ARMED = "m20260825_answer_attribution,m20260825_human_task,m20261010_card_retire"
REG_DDL = """
CREATE TABLE lineages (root TEXT PRIMARY KEY);
CREATE TABLE generations (id INTEGER PRIMARY KEY AUTOINCREMENT, root TEXT NOT NULL, generation INTEGER NOT NULL,
  promoted_at TEXT, retired_at TEXT, UNIQUE(root, generation));
CREATE TABLE canonical (root TEXT PRIMARY KEY, generation_id INTEGER NOT NULL, tmux_session TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'online');
"""


def _registry(d):
    """intake: g5 retired, g6 canonical. gm: g102 canonical."""
    c = sqlite3.connect(os.path.join(d, "orchestra-registry.db"))
    c.executescript(REG_DDL)
    for root, gens, cur in (("intake", (5, 6), 6), ("gm", (101, 102), 102)):
        for n in gens:
            gid = c.execute("INSERT INTO generations(root, generation, promoted_at, retired_at) VALUES (?,?,?,?)",
                            [root, n, "2026-11-01T00:00:00+00:00",
                             None if n == cur else "2026-10-31T00:00:00Z"]).lastrowid
            if n == cur:
                c.execute("INSERT INTO canonical VALUES (?,?,?, 'online')", (root, gid, root))
    c.commit()
    c.close()


@pytest.fixture(autouse=True)
def fenced(tmp_path, monkeypatch):
    h = tmp_path / "home"
    (h / "runtime").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(h))
    monkeypatch.setenv("NTFY_TOKEN_FILE", NO_NTFY)
    monkeypatch.setenv("ORCHESTRA_DIR", str(tmp_path / "orch"))
    monkeypatch.setenv("OUTWARD_LEDGER_PATH", str(tmp_path / "outward-actions.db"))
    monkeypatch.setenv("ORCHESTRA_CONFIG", str(tmp_path / "none.toml"))
    monkeypatch.delenv("OUTWARD_CLAIM_TTL_S", raising=False)
    # The live host arms these column batches by sentinel (~/runtime); arm the same ones so CI (empty HOME) sees
    # the live schema.
    monkeypatch.setenv("APPROVAL_DDL_ARMED", LIVE_ARMED)
    return h


@pytest.fixture
def store(tmp_path, monkeypatch):
    _registry(str(tmp_path))
    s = ApprovalStore(db_path=str(tmp_path / "tasks.db"))
    s.migrate()
    monkeypatch.setenv("APPROVAL_DB_PATH", s.db_path)
    return s


def _row(store, rid):
    c = sqlite3.connect(store.db_path)
    c.row_factory = sqlite3.Row
    try:
        return dict(c.execute("SELECT * FROM approval_requests WHERE id=?", [rid]).fetchone())
    finally:
        c.close()


def _count(store):
    c = sqlite3.connect(store.db_path)
    try:
        return c.execute("SELECT COUNT(*) FROM approval_requests").fetchone()[0]
    finally:
        c.close()


def _offer(store, author="intake-g6", **kw):
    return store.create(from_agent=author, question="Draft the reply to Sam?", worker_kind="pane",
                        options=["Yes", "Not now"], summary="Sam asked for the deck on Monday.", **kw)


def _answered_and_acked(store, rid, answer="Not now"):
    store.record_answer(rid, answer, None, surface="phone", answered_by="operator")
    store.mark_resumed_fired(rid)
    assert store.ack(rid)
    r = _row(store, rid)
    assert r["status"] == "resumed" and r["resumed_at"] and r["resume_acked_at"]


def _no_ledger(rid):
    return False


# ------------------------------------------------------------------ in place
def test_answered_card_goes_pending_in_place_with_history(store):
    rid = _offer(store)
    _answered_and_acked(store, rid)
    n = _count(store)
    ok, why, seq, changed = store.repush(rid, "intake-g6", "still open: the deck for Sam",
                                         ledger_has_card=_no_ledger)
    assert ok, why
    assert (seq, changed) == (1, True)
    r = _row(store, rid)
    assert _count(store) == n                                    # no new card
    assert r["status"] == "pending"
    assert r["question"] == "still open: the deck for Sam"
    for col in ("answer", "answer_text", "option_n", "answered_at", "resumed_at", "resume_acked_at",
                "last_attempt_at", "notified_at"):
        assert r.get(col) is None, col
    assert r["resume_attempts"] == 0
    # history keeps the earlier answer and the earlier title
    assert "REPUSHED" in r["summary"] and "#1" in r["summary"]
    assert "Not now" in r["summary"] and "Draft the reply to Sam?" in r["summary"]
    assert r["summary"].startswith("Sam asked for the deck on Monday.")
    assert "by operator" in r["summary"] and "from phone" in r["summary"]
    assert json.loads(r["evidence"])["repush"]["seq"] == 1


def test_history_keeps_the_typed_note(store):
    """review r1 SF2: the operator's words are part of the earlier answer."""
    rid = _offer(store)
    store.record_answer(rid, "Not now", "after the board meeting", surface="watch", answered_by="operator")
    store.mark_resumed_fired(rid)
    assert store.ack(rid)
    assert store.repush(rid, "intake-g6", "still open", ledger_has_card=_no_ledger)[0]
    assert "after the board meeting" in _row(store, rid)["summary"]


def test_the_reminder_clock_restarts(store):
    """review r1 SF3: 'unanswered' attention rules time from created_at and the expiry sweep reads expires_at."""
    from datetime import datetime, timedelta, timezone
    rid = _offer(store)
    old_created = (datetime.now(timezone.utc) - timedelta(days=5)).isoformat()
    old_expires = (datetime.now(timezone.utc) - timedelta(days=4)).isoformat()      # a 1-day card, long expired
    c = sqlite3.connect(store.db_path)
    c.execute("UPDATE approval_requests SET created_at=?, expires_at=? WHERE id=?", [old_created, old_expires, rid])
    c.commit()
    c.close()
    assert store.repush(rid, "intake-g6", "still open", ledger_has_card=_no_ledger)[0]
    assert store.repush(rid, "intake-g6", "still open again", ledger_has_card=_no_ledger)[0]
    r = _row(store, rid)
    created = datetime.fromisoformat(r["created_at"])
    expires = datetime.fromisoformat(r["expires_at"])
    assert datetime.now(timezone.utc) - created < timedelta(minutes=1)
    assert abs((expires - created) - timedelta(days=1)) < timedelta(seconds=5)      # same lifetime, from now
    assert json.loads(r["evidence"])["repush"]["first_created_at"] == old_created    # kept across repushes


def test_a_card_with_an_unreadable_lifetime_gets_the_default_one(store):
    """delta review LOW3: an expires_at that cannot be read, or is not after created_at, never leaves the reminder
    expired on arrival."""
    from datetime import datetime, timedelta, timezone
    from approval_config import EXPIRY_HOURS
    rid = _offer(store)
    c = sqlite3.connect(store.db_path)
    c.execute("UPDATE approval_requests SET expires_at='not a time' WHERE id=?", [rid])
    c.commit()
    c.close()
    assert store.repush(rid, "intake-g6", "still open", ledger_has_card=_no_ledger)[0]
    r = _row(store, rid)
    life = datetime.fromisoformat(r["expires_at"]) - datetime.fromisoformat(r["created_at"])
    assert abs(life - timedelta(hours=EXPIRY_HOURS)) < timedelta(seconds=5)


def test_a_concurrent_repush_of_the_same_seq_is_a_retry_not_a_refusal(store, monkeypatch):
    """review r1 LOW6: two callers with the same --seq; the loser gets the retry result."""
    import seat_identity
    rid = _offer(store)
    real = seat_identity.may_annotate
    raced = []

    def racing(reg, caller, author):
        if not raced:                                     # between our read and our write, the other caller lands
            raced.append(1)
            assert store.repush(rid, caller, "still open", seq=1, ledger_has_card=_no_ledger)[3] is True
        return real(reg, caller, author)

    monkeypatch.setattr(seat_identity, "may_annotate", racing)
    ok, why, seq, changed = store.repush(rid, "intake-g6", "still open", seq=1, ledger_has_card=_no_ledger)
    assert ok and (seq, changed) == (1, False), why
    assert _row(store, rid)["summary"].count("REPUSHED") == 1


def test_answer_after_repush_is_a_fresh_answer(store):
    rid = _offer(store)
    _answered_and_acked(store, rid)
    assert store.repush(rid, "intake-g6", "still open: deck", ledger_has_card=_no_ledger)[0]
    store.record_answer(rid, "Yes", None, surface="watch", answered_by="operator")
    r = _row(store, rid)
    assert r["status"] == "answered" and r["answer"] == "Yes"
    assert r["resumed_at"] is None and r["resume_acked_at"] is None   # the resume path sees a first answer


def test_second_answer_resumes_once_and_repush_resumes_nothing(store, monkeypatch):
    """gm msg_962f1875: answer -> ack -> repush -> answer again = exactly one new inbox row, zero duplicate
    resumes. The real resume path runs; only its two side-effect seams (inbox row, pane inject) are recorded."""
    import approval_resume as ar
    inbox, injects = [], []
    monkeypatch.setattr(ar, "_default_msg_send", lambda row, body: inbox.append((row["id"], row["answer"])))
    monkeypatch.setattr(ar, "_default_resolve", lambda agent: ("intake", None))
    monkeypatch.setattr(ar, "_default_inject", lambda session, text: (injects.append(text), (True, {}))[1])
    rid = _offer(store)
    store.record_answer(rid, "Not now", None)
    ar.fire_resume(store.get(rid), store)
    assert store.ack(rid)
    assert inbox == [(rid, "Not now")] and len(injects) == 1
    assert store.repush(rid, "intake-g6", "still open: the deck", ledger_has_card=_no_ledger)[0]
    assert inbox == [(rid, "Not now")] and len(injects) == 1        # the repush itself resumes nothing
    store.record_answer(rid, "Yes", None)
    ar.fire_resume(store.get(rid), store)
    assert inbox == [(rid, "Not now"), (rid, "Yes")]                 # exactly one new inbox row
    assert len(injects) == 2 and "Yes" in injects[1]
    assert store.get(rid)["resume_attempts"] == 1                    # counted as a first attempt


def _authored_menu(store, author="intake-g6"):
    """What `approval.py request --options` files: kind 'menu', a {question, options} menu, no pane behind it. Every
    live intake and postcall card has this shape."""
    q = "Draft the reply to Sam?"
    return store.create(from_agent=author, question=q, worker_kind="pane", kind="menu", options=["Yes", "Not now"],
                        menu={"question": q, "options": [{"n": "1", "label": "Yes", "input_kind": "direct"},
                                                         {"n": "2", "label": "Not now", "input_kind": "direct"}]})


def test_an_authored_menu_card_is_repushed_with_its_menu_question(store):
    rid = _authored_menu(store)
    store.record_answer(rid, "option", None, option_n=2)
    store.mark_resumed_fired(rid)
    assert store.ack(rid)
    ok, why, seq, changed = store.repush(rid, "intake-g6", "still open: the deck", ledger_has_card=_no_ledger)
    assert ok and changed, why
    r = _row(store, rid)
    assert r["status"] == "pending" and r["option_n"] is None
    assert r["question"] == json.loads(r["menu"])["question"] == "still open: the deck"
    assert len(json.loads(r["menu"])["options"]) == 2                     # the buttons are kept


def test_an_authored_menu_resumes_once_on_the_next_answer(store, monkeypatch):
    import approval_resume as ar
    inbox, injects = [], []
    monkeypatch.setattr(ar, "_default_msg_send", lambda row, body: inbox.append((row["id"], row["option_n"])))
    monkeypatch.setattr(ar, "_default_resolve", lambda agent: ("intake", None))
    monkeypatch.setattr(ar, "_default_inject", lambda session, text: (injects.append(text), (True, {}))[1])
    monkeypatch.setattr(ar, "_session_is_live", lambda *a, **k: False)
    rid = _authored_menu(store)
    store.record_answer(rid, "option", None, option_n=2)
    ar.fire_resume(store.get(rid), store)
    store.ack(rid)
    assert len(inbox) == 1
    assert store.repush(rid, "intake-g6", "still open", ledger_has_card=_no_ledger)[0]
    assert len(inbox) == 1
    store.record_answer(rid, "option", None, option_n=1)
    ar.fire_resume(store.get(rid), store)
    assert inbox == [(rid, "2"), (rid, "1")]                                 # one new inbox row, the new pick


def test_pending_card_keeps_pending_and_counts_seq(store):
    rid = _offer(store)
    assert store.repush(rid, "intake-g6", "still open: one", ledger_has_card=_no_ledger)[2] == 1
    ok, why, seq, changed = store.repush(rid, "intake-g6", "still open: two", ledger_has_card=_no_ledger)
    assert ok and (seq, changed) == (2, True)
    r = _row(store, rid)
    assert r["status"] == "pending" and r["question"] == "still open: two"
    assert r["summary"].count("REPUSHED") == 2


def test_existing_evidence_is_kept(store):
    rid = _offer(store, evidence={"obligation_id": "obl_1"})
    assert store.repush(rid, "intake-g6", "still open", ledger_has_card=_no_ledger)[0]
    ev = json.loads(_row(store, rid)["evidence"])
    assert ev["obligation_id"] == "obl_1" and ev["repush"]["seq"] == 1


# ------------------------------------------------------------------ retries
def test_same_seq_again_changes_nothing(store):
    rid = _offer(store)
    _answered_and_acked(store, rid)
    assert store.repush(rid, "intake-g6", "still open", seq=3, ledger_has_card=_no_ledger)[1:] == (None, 3, True)
    before = _row(store, rid)
    ok, why, seq, changed = store.repush(rid, "intake-g6", "still open", seq=3, ledger_has_card=_no_ledger)
    assert ok and (seq, changed) == (3, False)
    assert _row(store, rid) == before
    ok, why, seq, changed = store.repush(rid, "intake-g6", "still open", seq=2, ledger_has_card=_no_ledger)
    assert ok and (seq, changed) == (2, False)                 # an older seq is a retry too
    ok, why, seq, changed = store.repush(rid, "intake-g6", "still open", ledger_has_card=_no_ledger)
    assert ok and (seq, changed) == (4, True)


def test_a_retry_of_an_old_seq_on_an_answered_card_is_not_reopened(store):
    rid = _offer(store)
    assert store.repush(rid, "intake-g6", "still open", seq=1, ledger_has_card=_no_ledger)[0]
    store.record_answer(rid, "Yes", None)
    ok, why, seq, changed = store.repush(rid, "intake-g6", "still open", seq=1, ledger_has_card=_no_ledger)
    assert ok and not changed
    assert _row(store, rid)["status"] == "answered"


# ------------------------------------------------------------------ refusals
@pytest.mark.parametrize("caller", ["gm", "gm-g102", "postcall", "intake-g5"])
def test_only_the_author_seat_may_repush(store, caller):
    rid = _offer(store)
    ok, why, _, _ = store.repush(rid, caller, "still open", ledger_has_card=_no_ledger)
    assert not ok and why
    assert _row(store, rid)["question"] == "Draft the reply to Sam?"


@pytest.mark.parametrize("caller", ["intake", "intake-g6"])
def test_the_author_root_and_current_generation_may_repush(store, caller):
    rid = _offer(store, author="intake-g5")
    assert store.repush(rid, caller, "still open", ledger_has_card=_no_ledger)[0]


def test_answered_card_whose_resume_is_in_flight_is_refused(store):
    rid = _offer(store)
    store.record_answer(rid, "Yes", None)
    ok, why, _, _ = store.repush(rid, "intake-g6", "still open", ledger_has_card=_no_ledger)
    assert not ok and "answered" in why
    assert _row(store, rid)["status"] == "answered"


@pytest.mark.parametrize("status", ["expired", "discarded", "resume_failed", "stale_target", "resolved_elsewhere"])
def test_other_end_states_are_refused(store, status):
    rid = _offer(store)
    c = sqlite3.connect(store.db_path)
    c.execute("UPDATE approval_requests SET status=? WHERE id=?", [status, rid])
    c.commit()
    c.close()
    ok, why, _, _ = store.repush(rid, "intake-g6", "still open", ledger_has_card=_no_ledger)
    assert not ok and status in why


@pytest.mark.parametrize("kw", [
    dict(kind="menu", menu={"question": "q", "options": [], "source_session": "intake"}),     # a live pane menu
    dict(kind="menu", origin="menu_bridge", menu={"question": "q", "options": []}),
    dict(kind="menu", menu={"question": "q", "options": [], "bridge": {"kind": "headless"}}),
    dict(kind="menu", op_key="menu:intake:abc", menu={"question": "q", "options": []}),
    dict(kind="menu", menu={"question": "q", "options": [], "parts": [{"question": "a"}, {"question": "b"}]}),
    dict(kind="menu", menu={"question": "q", "options": []}, evidence={"send_approval": {"key_id": "k"}}),
    dict(origin="gate"), dict(origin="headless"), dict(kind="human_task")])
def test_cards_with_their_own_answer_machinery_are_refused(store, kw):
    rid = _offer(store, **kw)
    ok, why, _, _ = store.repush(rid, "intake-g6", "still open", ledger_has_card=_no_ledger)
    assert not ok and why


@pytest.mark.parametrize("held", [True, None])
def test_ledger_settled_or_unreadable_is_refused(store, held):
    rid = _offer(store)
    ok, why, _, _ = store.repush(rid, "intake-g6", "still open", ledger_has_card=lambda r: held)
    assert not ok and "ledger" in why


@pytest.mark.parametrize("title", ["", "   ", None])
def test_a_title_is_required(store, title):
    rid = _offer(store)
    ok, why, _, _ = store.repush(rid, "intake-g6", title, ledger_has_card=_no_ledger)
    assert not ok and "title" in why


def test_unknown_card_is_refused(store):
    ok, why, _, _ = store.repush("apr_nope", "intake-g6", "still open", ledger_has_card=_no_ledger)
    assert not ok and "apr_nope" in why


# ------------------------------------------------------------------ the push
@pytest.fixture
def pushes(store, monkeypatch):
    import approval_notify as N
    sent = []

    def fake_notify(rid, store=None):
        (store or ApprovalStore()).set_notified(rid)
        sent.append(rid)

    monkeypatch.setattr(N, "notify", fake_notify)
    return sent


def test_one_push_per_card_and_seq(store, pushes):
    import approval_notify as N
    rid = _offer(store)
    assert store.repush(rid, "intake-g6", "still open", seq=1, ledger_has_card=_no_ledger)[0]
    assert N.repush_notify(rid, 1, store=store) == "sent"
    assert N.repush_notify(rid, 1, store=store) == "already"   # a retry of the same seq
    assert store.repush(rid, "intake-g6", "still open", seq=2, ledger_has_card=_no_ledger)[0]
    assert N.repush_notify(rid, 2, store=store) == "sent"
    assert N.repush_notify(rid, 1, store=store) == "already"   # an old seq retried after a newer one went out
    assert pushes == [rid, rid]


def test_a_push_held_for_quiet_hours_and_then_retried_goes_out_once(store, monkeypatch):
    """review r1 SF1: held (quiet hours), the backstop delivers it later, the caller retries the same seq."""
    import approval_notify as N
    rid = _offer(store)
    assert store.repush(rid, "intake-g6", "still open", seq=1, ledger_has_card=_no_ledger)[0]
    monkeypatch.setattr(N, "notify", lambda r, store=None: None)          # quiet hours: held, nothing stamped
    assert N.repush_notify(rid, 1, store=store) == "not_sent"
    store.set_notified(rid)                                                # the backstop delivers it after quiet
    calls = []
    monkeypatch.setattr(N, "notify", lambda r, store=None: calls.append(r))
    assert N.repush_notify(rid, 1, store=store) == "already"
    assert calls == []


def test_a_retry_after_the_card_was_answered_pushes_nothing(store, pushes):
    import approval_notify as N
    rid = _offer(store)
    assert store.repush(rid, "intake-g6", "still open", seq=1, ledger_has_card=_no_ledger)[0]
    store.record_answer(rid, "Yes", None)
    assert N.repush_notify(rid, 1, store=store) == "not_pending"
    assert pushes == []


def test_a_seq_that_died_mid_send_is_never_resent(store, monkeypatch, pushes):
    import approval_notify as N
    import outward_ledger as L
    rid = _offer(store)
    assert store.repush(rid, "intake-g6", "still open", seq=1, ledger_has_card=_no_ledger)[0]

    def refused(*a, **k):
        raise L.LedgerRefused("uncertain", "an earlier try may have sent")

    monkeypatch.setattr(L, "claim_direct", refused)
    assert N.repush_notify(rid, 1, store=store) == "uncertain"
    assert pushes == []


def test_a_push_that_did_not_go_can_be_retried(store, monkeypatch):
    import approval_notify as N
    rid = _offer(store)
    monkeypatch.setattr(N, "notify", lambda rid, store=None: None)     # policy held it: nothing stamped
    assert N.repush_notify(rid, 1, store=store) == "not_sent"
    calls = []
    monkeypatch.setattr(N, "notify", lambda r, store=None: (calls.append(r), store.set_notified(r)))
    assert N.repush_notify(rid, 1, store=store) == "sent"
    assert calls == [rid]


def test_a_push_that_raised_can_be_retried(store, monkeypatch):
    import approval_notify as N
    rid = _offer(store)

    def boom(rid, store=None):
        raise RuntimeError("ntfy down")

    monkeypatch.setattr(N, "notify", boom)
    assert N.repush_notify(rid, 1, store=store) == "not_sent"
    monkeypatch.setattr(N, "notify", lambda r, store=None: store.set_notified(r))
    assert N.repush_notify(rid, 1, store=store) == "sent"


def test_banner_replaces_the_old_one_and_shows_the_new_title(store, monkeypatch):
    import apns_sender as A
    rid = _offer(store)
    first = A.card_from_approval(_row(store, rid))
    assert store.repush(rid, "intake-g6", "still open: the deck", ledger_has_card=_no_ledger)[0]
    again = A.card_from_approval(_row(store, rid))
    seen = []
    monkeypatch.setattr(A, "_post_one", lambda post, provider, tok, body, collapse_id:
                        (seen.append((collapse_id, json.loads(body)["aps"]["alert"]["body"])), (200, "ok"))[1])
    for card in (first, again):
        A.send_card(card, [{"token": "t", "bundle_id": "b", "platform": "iphone"}],
                    provider=None, post=None, unregister=lambda t: None)
    assert seen[0][0] == seen[1][0] == rid                     # same collapse id: the banner is replaced
    assert seen[1][1] == "still open: the deck"


# ------------------------------------------------------------------ CLI
def _cli(store, tmp_path, *args):
    env = {**os.environ, "APPROVAL_DB_PATH": store.db_path, "HOME": os.environ["HOME"],
           "NTFY_TOKEN_FILE": NO_NTFY, "WATCH_GATEWAY_URL": "http://127.0.0.1:9",
           "ORCHESTRA_DIR": str(tmp_path / "orch"), "OUTWARD_LEDGER_PATH": str(tmp_path / "outward-actions.db"),
           "ORCHESTRA_CONFIG": str(tmp_path / "none.toml"), "APPROVAL_DDL_ARMED": LIVE_ARMED}
    env.pop("TMUX_PANE", None)
    env.pop("TMUX", None)
    return subprocess.run([sys.executable, os.path.join(HERE, "approval.py"), *args],
                          capture_output=True, text=True, env=env, timeout=60)


def test_cli_repush_updates_in_place_and_reports_the_push(store, tmp_path):
    rid = _offer(store)
    _answered_and_acked(store, rid)
    p = _cli(store, tmp_path, "repush", "--id", rid, "--from", "intake-g6", "--title", "still open: deck",
             "--seq", "1")
    # ntfy is fenced (no token) and there is no direct push: the card is updated, the push is not sent
    assert p.returncode == 6, (p.returncode, p.stdout, p.stderr)
    r = _row(store, rid)
    assert r["status"] == "pending" and r["question"] == "still open: deck"
    p2 = _cli(store, tmp_path, "repush", "--id", rid, "--from", "intake-g6", "--title", "still open: deck",
              "--seq", "1")
    assert p2.returncode == 6
    assert _row(store, rid)["summary"].count("REPUSHED") == 1      # the retry did not repush the card again


def test_cli_refuses_a_foreign_seat(store, tmp_path):
    rid = _offer(store)
    p = _cli(store, tmp_path, "repush", "--id", rid, "--from", "postcall", "--title", "still open")
    assert p.returncode == 4 and "REFUSED" in p.stderr
    assert _row(store, rid)["question"] == "Draft the reply to Sam?"


# ------------------------------------------------------------------ --if-answered-at (postcall-dev msg_b63d2dee)
def test_if_never_answered_repushes_an_unanswered_card(store):
    rid = _offer(store)
    ok, why, seq, changed = store.repush(rid, "intake-g6", "still open", ledger_has_card=_no_ledger,
                                         if_answered_at="none")
    assert ok and changed, why


def test_if_never_answered_refuses_an_answer_that_landed_and_was_resumed_since(store):
    """The race: the caller read 'unanswered', then an answer landed and was resumed (an authored menu self-acks on
    delivery), so the card is 'resumed' and a plain repush would clear an answer its author never consumed."""
    rid = _offer(store)
    _answered_and_acked(store, rid, answer="Yes")
    before = _row(store, rid)
    ok, why, _, _ = store.repush(rid, "intake-g6", "still open", ledger_has_card=_no_ledger, if_answered_at="none")
    assert not ok and why.startswith("answered-since") and "Yes" in why
    assert _row(store, rid) == before                                # nothing changed: the answer stands


def test_if_answered_at_the_stamp_read_repushes_and_a_newer_answer_refuses(store):
    rid = _offer(store)
    _answered_and_acked(store, rid, answer="Not now")
    seen = _row(store, rid)["answered_at"]
    assert store.repush(rid, "intake-g6", "still open", ledger_has_card=_no_ledger, if_answered_at=seen)[0]
    _answered_and_acked(store, rid, answer="Yes")                    # answered again after the repush
    ok, why, _, _ = store.repush(rid, "intake-g6", "still open", ledger_has_card=_no_ledger, if_answered_at=seen)
    assert not ok and why.startswith("answered-since")


def test_an_answer_landing_during_the_call_is_reported_as_answered_since(store, monkeypatch):
    import seat_identity
    rid = _offer(store)
    real = seat_identity.may_annotate
    raced = []

    def racing(reg, caller, author):
        if not raced:                       # between our read and our write: answered and resumed
            raced.append(1)
            _answered_and_acked(store, rid, answer="Yes")
        return real(reg, caller, author)

    monkeypatch.setattr(seat_identity, "may_annotate", racing)
    ok, why, _, _ = store.repush(rid, "intake-g6", "still open", ledger_has_card=_no_ledger, if_answered_at="none")
    assert not ok and why.startswith("answered-since"), why
    assert _row(store, rid)["answer"] == "Yes"


def test_cli_if_answered_at_refuses_with_exit_4(store, tmp_path):
    rid = _offer(store)
    _answered_and_acked(store, rid)
    p = _cli(store, tmp_path, "repush", "--id", rid, "--from", "intake-g6", "--title", "still open",
             "--if-answered-at", "none")
    assert p.returncode == 4 and "REFUSED: answered-since" in p.stderr, (p.returncode, p.stderr[-300:])
    assert _row(store, rid)["status"] == "resumed"


def test_a_dismissed_card_is_refused_as_dismissed_not_as_answered_since(store):
    """review r1 SF1: mark_discarded stamps answered_at with no answer; never tell the caller to apply None."""
    rid = _offer(store)
    c = sqlite3.connect(store.db_path)
    c.execute("UPDATE approval_requests SET status='discarded', answered_at='2026-12-01T22:00:00+00:00' WHERE id=?",
              [rid])
    c.commit()
    c.close()
    ok, why, _, _ = store.repush(rid, "intake-g6", "still open", ledger_has_card=_no_ledger, if_answered_at="none")
    assert not ok and "discarded" in why and not why.startswith("answered-since")


@pytest.mark.parametrize("unset", ["none", "null", "", "NONE"])
def test_unset_spellings_all_mean_no_answer(store, unset):
    rid = _offer(store)
    assert store.repush(rid, "intake-g6", "still open", ledger_has_card=_no_ledger, if_answered_at=unset)[0]


def test_a_card_dismissed_during_the_call_is_changed_under_us_not_answered_since(store, monkeypatch):
    """delta review LOW4: the race branch also needs a real answer before it says answered-since."""
    import seat_identity
    rid = _offer(store)
    real = seat_identity.may_annotate
    raced = []

    def racing(reg, caller, author):
        if not raced:
            raced.append(1)
            c = sqlite3.connect(store.db_path)
            c.execute("UPDATE approval_requests SET status='discarded', answered_at='2026-12-01T22:00:00+00:00' "
                      "WHERE id=?", [rid])
            c.commit()
            c.close()
        return real(reg, caller, author)

    monkeypatch.setattr(seat_identity, "may_annotate", racing)
    ok, why, _, _ = store.repush(rid, "intake-g6", "still open", ledger_has_card=_no_ledger, if_answered_at="none")
    assert not ok and "changed under us" in why, why
