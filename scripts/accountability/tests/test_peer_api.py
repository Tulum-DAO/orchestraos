"""Register peer API (friday): scoped read/write of the obligations register.

Written before the module (gm GO msg_1e194bac). The rules under test: no message text ever
leaves (items.text, evidence.excerpt, card summaries), a commission dedupes exactly like
intake/postcall sightings, a peer touches only rows it filed, unknown callers get nothing.
"""
import json
import os
import sqlite3
import time

import pytest

from accountability import ledger

SENTINEL = "ZZ-SENTINEL-BODY-7731"


@pytest.fixture(autouse=True)
def fence(tmp_path, monkeypatch):
    """Live stores are never touched: register, approvals and the push channel all point at scratch."""
    monkeypatch.setenv("ACCOUNTABILITY_DB", str(tmp_path / "acct" / "obligations.db"))
    monkeypatch.setenv("APPROVAL_DB_PATH", str(tmp_path / "approvals.db"))
    monkeypatch.setenv("NTFY_TOKEN_FILE", str(tmp_path / "no-such-ntfy-token"))
    monkeypatch.setenv("REGISTER_PEER_AUDIT_LOG", str(tmp_path / "audit.log"))
    assert "/.orchestra/state/accountability/" not in os.environ["ACCOUNTABILITY_DB"]
    assert not os.path.exists(os.environ["NTFY_TOKEN_FILE"])


@pytest.fixture
def api(monkeypatch):
    """These tests pin the NARROW guarantees (and the writes), so friday is pinned narrow here. The full
    profile has its own suite: test_peer_api_profiles.py."""
    from types import MappingProxyType
    from accountability import peer_api
    monkeypatch.setattr(peer_api, "READ_PROFILE", MappingProxyType({}))
    return peer_api


@pytest.fixture
def store(tmp_path):
    """A minimal intake store: two items with gists, one without, all carrying the sentinel body."""
    p = str(tmp_path / "intake-store.db")
    con = sqlite3.connect(p)
    con.executescript("""
      CREATE TABLE items (id TEXT PRIMARY KEY, source TEXT, thread TEXT, sender TEXT, from_me INTEGER,
        ts INTEGER, text TEXT, url TEXT, meta TEXT, source_id TEXT, summary TEXT, due TEXT, ingested_at INTEGER);
      CREATE TABLE classification (item_id TEXT, klass TEXT, confidence REAL, reason TEXT, stage TEXT,
        card_eligible INTEGER, classified_at INTEGER);
    """)
    now = int(time.time())
    rows = [("whatsapp:a", "whatsapp", "t1", "Dana", 0, now - 600, f"body {SENTINEL}", "Dana asks for the deck by Friday"),
            ("imessage:b", "imessage", "t2", "Mom", 0, now - 1200, f"body {SENTINEL}", "Mom asks about Christmas plans"),
            ("imessage:c", "imessage", "t3", "Sam", 0, now - 1800, f"body {SENTINEL}", None),
            ("whatsapp:old", "whatsapp", "t4", "Old", 0, now - 3 * 86400, f"body {SENTINEL}", "too old to count")]
    for r in rows:
        con.execute("INSERT INTO items (id, source, thread, sender, from_me, ts, text, summary) VALUES (?,?,?,?,?,?,?,?)", r)
    con.execute("INSERT INTO classification VALUES ('whatsapp:a','client',0.9,?, 'jev', 1, ?)", (f"reason {SENTINEL}", now))
    con.commit(); con.close()
    return p


def _cards():
    return [{"id": "apr_other", "from_agent": "pm-intentmagic", "status": "pending", "created_at": "2026-12-19T09:00:00Z",
             "question": "Ship PR #94?", "summary": "Decide by: today · If no answer: wait · Cost of waiting: none"},
            {"id": "apr_1", "from_agent": "intake-dev", "status": "pending", "created_at": "2026-12-19T10:00:00Z",
             "question": "Dana: want an agent to draft the deck?",
             "summary": f"Decide by: Mon Dec 21, 12:00 ZoneX · If no answer: nothing is sent · Cost of waiting: Dana waits\n\nHe wrote: {SENTINEL}"}]


def _seed_intake_row():
    return ledger.record(person="Dana Reyes", what="send Dana the pitch deck", direction="promised",
                         source="message", source_ref="message:whatsapp:a", excerpt=f"I'll send it {SENTINEL}",
                         offer="want an agent to draft the deck?", owning_agent="pm-dana")


def _blob(x):
    return json.dumps(x, default=str)


# ---------------------------------------------------------------- 1. no message text leaves

def test_no_message_text_in_any_read(api, store):
    _seed_intake_row()
    outs = [api.open_obligations("friday"),
            api.pending_cards("friday", cards_reader=_cards),
            api.ingest_summary("friday", hours=24, store_path=store),
            api.check("friday", person="Dana Reyes", what="send Dana the pitch deck")]
    for code, body in outs:
        assert code == 200
        assert SENTINEL not in _blob(body)


def test_cards_carry_decide_by_and_default_not_the_summary(api):
    seed = _seed_intake_row(); ledger.mark_offered(seed["id"], "apr_1")
    code, body = api.pending_cards("friday", cards_reader=_cards)
    assert [c["id"] for c in body["cards"]] == ["apr_1"]   # other projects' cards never show
    c = body["cards"][0]
    assert c["obligation_id"] == seed["id"]
    assert c["decide_by"] == "Mon Dec 21, 12:00 ZoneX"
    assert c["default"] == "nothing is sent"
    assert "summary" not in c


def test_ingest_counts_and_says_how_many_have_no_gist(api, store):
    code, body = api.ingest_summary("friday", hours=24, store_path=store)
    assert body["counts"]["by_source"] == {"whatsapp": 1, "imessage": 2}
    assert len(body["gists"]) == 2
    assert body["without_summary"] == 1
    assert "1 more without a summary" in body["note"]


# ---------------------------------------------------------------- 2. dedupe like intake/postcall

def test_commission_matching_an_intake_row_attaches_and_files_no_card(api):
    seed = _seed_intake_row()
    filed = []
    code, body = api.commission("friday", {
        "person": "Dana Reyes", "what": "send Dana the pitch deck", "direction": "promised", "kind": "work",
        "owner_seat": "pm-dana", "decide_by": "Mon Dec 21, 12:00 ZoneX", "default": "nothing happens",
        "ref": "msg_f1"}, card_filer=lambda **kw: filed.append(kw) or "apr_x")
    assert code == 200
    assert body["id"] == seed["id"] and body["attached"] is True and body["card_id"] is None
    assert filed == []
    assert len(ledger.open_obligations()) == 1


def test_same_ref_twice_is_one_row(api):
    b = {"person": "Ann Lee", "what": "book the venue walk-through", "direction": "promised", "kind": "work",
         "owner_seat": "gm", "decide_by": "Tue Dec 22, 12:00 ZoneX", "default": "nothing happens", "ref": "msg_f2"}
    c1, r1 = api.commission("friday", b, card_filer=lambda **kw: "apr_a")
    second = []
    c2, r2 = api.commission("friday", b, card_filer=lambda **kw: second.append(kw) or "apr_b")
    assert r1["id"] == r2["id"] and r2["card_id"] == "apr_a" and second == []
    assert len(ledger.open_obligations()) == 1


def test_new_commission_files_one_card_from_the_caller_and_marks_offered(api):
    filed = []
    code, body = api.commission("friday", {
        "person": "Ann Lee", "what": "book the venue walk-through", "direction": "promised", "kind": "work",
        "owner_seat": "gm", "decide_by": "Tue Dec 22, 12:00 ZoneX", "default": "nothing happens",
        "ref": "msg_f3"}, card_filer=lambda **kw: filed.append(kw) or "apr_new")
    assert code == 201 and body["card_id"] == "apr_new" and body["attached"] is False
    assert len(filed) == 1 and filed[0]["from_agent"] == "friday"
    assert filed[0]["summary"].startswith("Decide by: Tue Dec 22, 12:00 ZoneX · If no answer: nothing happens")
    row = ledger.get(body["id"])
    assert row["status"] == "offered" and row["card_id"] == "apr_new" and row["owning_agent"] == "gm"
    assert ledger.evidence(body["id"])[0]["source"] == "friday"


def test_commission_rejects_missing_fields(api):
    code, body = api.commission("friday", {"person": "Ann Lee", "what": "x"}, card_filer=lambda **kw: "apr_z")
    assert code == 400 and "ref" in body["error"]


# ---------------------------------------------------------------- 3. own rows only

def test_status_on_a_row_friday_did_not_file_is_refused(api):
    seed = _seed_intake_row()
    code, body = api.set_status("friday", {"id": seed["id"], "status": "done", "note": "done"})
    assert code == 403
    assert ledger.get(seed["id"])["status"] == "open"


def test_status_on_own_row_moves_it(api):
    _, body = api.commission("friday", {
        "person": "Ann Lee", "what": "book the venue walk-through", "direction": "promised", "kind": "work",
        "owner_seat": "gm", "decide_by": "Tue Dec 22, 12:00 ZoneX", "default": "nothing happens", "ref": "msg_f4"},
        card_filer=lambda **kw: "apr_c")
    code, _ = api.set_status("friday", {"id": body["id"], "status": "handed", "note": "gm has it"})
    assert code == 200 and ledger.get(body["id"])["status"] == "handed"
    code, _ = api.set_status("friday", {"id": body["id"], "status": "open", "note": ""})
    assert code == 400


# ---------------------------------------------------------------- 4. unknown callers

@pytest.mark.parametrize("who", ["", "grok-bot", "gm", "intake-dev"])
def test_unknown_principal_gets_403_everywhere(api, store, who):
    calls = [lambda: api.open_obligations(who),
             lambda: api.pending_cards(who, cards_reader=_cards),
             lambda: api.ingest_summary(who, hours=24, store_path=store),
             lambda: api.check(who, person="a", what="b"),
             lambda: api.commission(who, {}, card_filer=lambda **kw: "apr"),
             lambda: api.set_status(who, {"id": "obl_x", "status": "done"})]
    for c in calls:
        assert c()[0] == 403


def test_every_call_is_audited_without_payload_text(api, store):
    api.check("friday", person="Ann Lee", what=f"x {SENTINEL}")
    log = open(os.environ["REGISTER_PEER_AUDIT_LOG"]).read()
    assert "friday" in log and "check" in log and SENTINEL not in log


# ---------------------------------------------------------------- revision 2 (review findings)

def test_attaching_never_grants_ownership(api):
    seed = _seed_intake_row()
    api.commission("friday", {"person": "Dana Reyes", "what": "send Dana the pitch deck", "direction": "promised",
                              "kind": "work", "owner_seat": "pm-dana", "decide_by": "Mon Dec 21, 12:00 ZoneX",
                              "default": "nothing happens", "ref": "msg_f5"}, card_filer=lambda **kw: "apr_q")
    code, _ = api.set_status("friday", {"id": seed["id"], "status": "dropped", "note": ""})
    assert code == 403 and ledger.get(seed["id"])["status"] == "open"


def test_a_finished_match_is_not_absorbed(api):
    seed = _seed_intake_row()
    ledger.mark_delivered(seed["id"], "apr_res", result_ref="link"); ledger.mark_reply_offered(seed["id"])
    code, body = api.commission("friday", {"person": "Dana Reyes", "what": "send Dana the pitch deck", "direction": "promised",
                                           "kind": "work", "owner_seat": "pm-dana", "decide_by": "Mon Dec 21, 12:00 ZoneX",
                                           "default": "nothing happens", "ref": "msg_f6"}, card_filer=lambda **kw: "apr_n")
    assert code == 201 and body["id"] != seed["id"] and body["prior"] == {"id": seed["id"], "status": "reply_offered"}


def test_unknown_id_is_404(api):
    assert api.set_status("friday", {"id": "obl_000000000000", "status": "done"})[0] == 404


def test_card_is_filed_without_tmux_pane_as_node(api, monkeypatch):
    monkeypatch.setenv("TMUX_PANE", "%9")
    seen = {}
    def fake_run(argv, env=None, **kw):
        seen["argv"], seen["env"] = argv, env
        class R: returncode = 0; stdout = "apr_live_1\n"; stderr = ""
        return R()
    monkeypatch.setattr(api.subprocess, "run", fake_run)
    cid = api.file_card_live(from_agent="friday", question="q?", summary="Decide by: x · If no answer: y · Cost of waiting: z")
    assert cid == "apr_live_1"
    assert isinstance(seen["argv"], list) and "--from" in seen["argv"] and seen["argv"][seen["argv"].index("--from") + 1] == "friday"
    assert seen["argv"][seen["argv"].index("--worker-kind") + 1] == "node"
    assert "TMUX_PANE" not in seen["env"]


def test_field_caps_and_bad_dates_are_400(api):
    base = {"person": "Ann Lee", "what": "x" * 301, "direction": "promised", "kind": "work", "owner_seat": "gm",
            "decide_by": "Tue Dec 22, 12:00 ZoneX", "default": "nothing happens", "ref": "msg_f7"}
    assert api.commission("friday", base, card_filer=lambda **kw: "apr")[0] == 400
    base.update(what="book it", by_when="next-ish")
    assert api.commission("friday", base, card_filer=lambda **kw: "apr")[0] == 400


def test_new_cards_over_the_daily_cap_are_held_not_lost(api, monkeypatch):
    monkeypatch.setattr(api, "CARDS_PER_DAY", 1)
    mk = lambda r: {"person": f"P{r}", "what": f"task number {r} for the venue", "direction": "promised", "kind": "work",
                    "owner_seat": "gm", "decide_by": "Tue Dec 22, 12:00 ZoneX", "default": "nothing happens", "ref": f"msg_c{r}"}
    c1, b1 = api.commission("friday", mk(1), card_filer=lambda **kw: "apr_1c")
    c2, b2 = api.commission("friday", mk(2), card_filer=lambda **kw: "apr_2c")
    assert b1["card_id"] == "apr_1c" and b2["card_id"] is None and "held" in b2["note"]
    assert ledger.get(b2["id"])["status"] == "open"


def test_reads_are_rate_limited(api, monkeypatch):
    monkeypatch.setattr(api, "READS_PER_HOUR", 2)
    assert api.check("friday", person="a", what="b")[0] == 200
    assert api.check("friday", person="a", what="b")[0] == 200
    assert api.check("friday", person="a", what="b")[0] == 429


def test_card_filing_failure_leaves_a_held_row_not_a_lost_one(api):
    def boom(**kw):
        raise RuntimeError("approval store down")
    code, body = api.commission("friday", {"person": "Ann Lee", "what": "book the venue walk-through", "direction": "promised",
                                           "kind": "work", "owner_seat": "gm", "decide_by": "Tue Dec 22, 12:00 ZoneX",
                                           "default": "nothing happens", "ref": "msg_f8"}, card_filer=boom)
    assert code == 201 and body["card_id"] is None and "held" in body["note"]
    assert ledger.get(body["id"])["status"] == "open" and not ledger.get(body["id"])["card_id"]


def test_a_recent_finished_match_is_not_absorbed(api):
    """Inside the 14-day follow-up window find_match DOES return a finished row; commission must still
    open a new row and only name the old one as prior."""
    seed = ledger.record(person="Dana Reyes", what="send Dana the pitch deck", direction="promised",
                         source="message", source_ref="message:whatsapp:r", ts=int(time.time()) - 3600,
                         excerpt=f"I'll send it {SENTINEL}", offer="want an agent to draft the deck?", owning_agent="pm-dana")
    ledger.mark_delivered(seed["id"], "apr_res2", result_ref="link")
    code, body = api.commission("friday", {"person": "Dana Reyes", "what": "send Dana the pitch deck", "direction": "promised",
                                           "kind": "work", "owner_seat": "pm-dana", "decide_by": "Mon Dec 21, 12:00 ZoneX",
                                           "default": "nothing happens", "ref": "msg_f9"}, card_filer=lambda **kw: "apr_r")
    assert code == 201 and body["id"] != seed["id"] and body["attached"] is False
    assert body["prior"] == {"id": seed["id"], "status": "delivered"}
    assert len(ledger.evidence(seed["id"])) == 1


# ---------------------------------------------------------------- code review findings (PR #963)

def _body(ref, **kw):
    b = {"person": "Ann Lee", "what": "book the venue walk-through", "direction": "promised", "kind": "work",
         "owner_seat": "gm", "decide_by": "Tue Dec 22, 12:00 ZoneX", "default": "nothing happens", "ref": ref}
    b.update(kw)
    return b


def test_contacts_never_leave_in_person_what_gist_or_sender(api, store):
    ledger.record(person="+1 555 010 0199", what="call back at jo@example.com or tel:+15550100199 by 2026-12-21",
                  direction="promised", source="message", source_ref="message:x", excerpt="e")
    code, body = api.open_obligations("friday")
    row = body["obligations"][0]
    assert row["person"] == "a contact"
    assert "jo@example.com" not in row["what"] and "5550100199" not in row["what"] and "2026-12-21" in row["what"]
    con = sqlite3.connect(store)
    con.execute("INSERT INTO items (id, source, sender, from_me, ts, text, summary) VALUES"
                " ('whatsapp:t','whatsapp','Dana (+1 555 123 4567)',0,?,'x','ring me at 555-123-4567')",
                (int(time.time()),))
    con.commit(); con.close()
    code, body = api.ingest_summary("friday", hours=24, store_path=store)
    blob = _blob(body)
    assert "555-123-4567" not in blob and "555 123 4567" not in blob


def test_open_match_wins_over_a_better_scoring_finished_row(api):
    open_row = ledger.record(person="Dana Reyes", what="send Dana the deck", direction="promised",
                             source="message", source_ref="message:o", excerpt="e")
    ledger.mark_offered(open_row["id"], "apr_open")
    done = ledger.record(person="Dana Reyes", what="send Dana the pitch deck v2", direction="promised",
                         source="message", source_ref="message:d", excerpt="e", similar=False)
    ledger.mark_delivered(done["id"], "apr_res", result_ref="link")
    filed = []
    code, body = api.commission("friday", _body("msg_r1", person="Dana Reyes", what="send Dana the pitch deck",
                                                owner_seat="pm-dana"), card_filer=lambda **kw: filed.append(kw) or "apr_dup")
    assert body["attached"] is True and body["id"] == open_row["id"] and filed == []


def test_held_card_retries_on_the_same_ref(api):
    def boom(**kw):
        raise RuntimeError("down")
    c1, b1 = api.commission("friday", _body("msg_h1"), card_filer=boom)
    assert b1["card_id"] is None and "held" in b1["note"]
    c2, b2 = api.commission("friday", _body("msg_h1"), card_filer=lambda **kw: "apr_retry")
    assert b2["id"] == b1["id"] and b2["card_id"] == "apr_retry"
    assert ledger.get(b1["id"])["status"] == "offered" and ledger.get(b1["id"])["card_id"] == "apr_retry"


def test_card_filing_runs_while_the_row_is_invisible_to_needing_card(api):
    seen = []
    def filer(**kw):
        seen.append(ledger.needing_card())
        return "apr_race"
    api.commission("friday", _body("msg_n1"), card_filer=filer)
    assert seen == [[]]


def test_a_row_carded_meanwhile_is_not_overwritten(api):
    def filer(**kw):
        oid = ledger.open_obligations()[0]["id"]
        ledger.mark_offered(oid, "apr_other_filer")
        return "apr_mine"
    closed = []
    code, body = api.commission("friday", _body("msg_c1"), card_filer=filer,
                                card_closer=lambda cid, who, why: closed.append(cid) or True)
    assert code == 409 and ledger.get(body["id"])["card_id"] == "apr_other_filer"
    assert closed == ["apr_mine"] and body["card_closed"] is True


def test_write_audit_lines_carry_no_payload(api):
    api.commission("friday", _body("msg_a1", what=f"book it {SENTINEL}"), card_filer=lambda **kw: "apr_x")
    assert api.set_status("friday", {"id": f"obl_{SENTINEL}", "status": "done"})[0] == 400
    log = open(os.environ["REGISTER_PEER_AUDIT_LOG"]).read()
    assert SENTINEL not in log


def test_summary_first_line_cannot_carry_quoted_text(api):
    seed = _seed_intake_row(); ledger.mark_offered(seed["id"], "apr_q")
    cards = lambda: [{"id": "apr_q", "from_agent": "intake-dev", "status": "pending", "created_at": "x",
                      "question": "q?", "summary": f"Decide by: Mon · If no answer: nothing. He wrote: {SENTINEL}"}]
    code, body = api.pending_cards("friday", cards_reader=cards)
    assert SENTINEL not in _blob(body) and body["cards"][0]["default"] == "nothing"


def test_unreadable_card_store_is_503(api):
    def broken():
        raise api.CardsUnavailable("rc 1")
    assert api.pending_cards("friday", cards_reader=broken)[0] == 503


def test_question_cannot_inject_options(api, monkeypatch):
    seen = {}
    def fake_run(argv, env=None, **kw):
        seen["argv"] = argv
        class R: returncode = 0; stdout = "apr_ok\n"; stderr = ""
        return R()
    monkeypatch.setattr(api.subprocess, "run", fake_run)
    api.file_card_live(from_agent="friday", question="--from=gm", summary="s")
    assert seen["argv"][-2:] == ["--", "--from=gm"]


def test_final_rows_cannot_be_reopened(api):
    _, body = api.commission("friday", _body("msg_f10"), card_filer=lambda **kw: "apr_f")
    assert api.set_status("friday", {"id": body["id"], "status": "done"}, card_closer=lambda *a: True)[0] == 200
    assert api.set_status("friday", {"id": body["id"], "status": "handed"})[0] == 409


def test_commissions_per_day_are_capped(api, monkeypatch):
    monkeypatch.setattr(api, "COMMISSIONS_PER_DAY", 1)
    assert api.commission("friday", _body("msg_d1"), card_filer=lambda **kw: "apr_d")[0] == 201
    assert api.commission("friday", _body("msg_d2", person="Bo Chan"), card_filer=lambda **kw: "apr_e")[0] == 429


# ---------------------------------------------------------------- intake-dev review (PR #963)

def _uncarded_intake_row(person="Dana Reyes", what="send Dana the deck"):
    return ledger.record(person=person, what=what, direction="promised", source="intake:whatsapp",
                         source_ref="intake:whatsapp:u", excerpt="e")   # no offer: nobody was ever offered it


def test_commission_cards_a_matching_row_nobody_was_offered(api):
    seed = _uncarded_intake_row()
    filed = []
    code, body = api.commission("friday", _body("msg_b2", person="Dana Reyes", what="send Dana the deck",
                                                owner_seat="pm-dana"), card_filer=lambda **kw: filed.append(kw) or "apr_b2")
    assert body["id"] == seed["id"] and body["attached"] is True and body["card_id"] == "apr_b2"
    assert len(filed) == 1 and filed[0]["from_agent"] == "friday"
    row = ledger.get(seed["id"])
    assert row["status"] == "offered" and row["card_id"] == "apr_b2" and row["owning_agent"] == "pm-dana"


def test_commission_re_cards_a_declined_row(api):
    seed = _seed_intake_row(); ledger.mark_offered(seed["id"], "apr_old"); ledger.mark_declined(seed["id"])
    code, body = api.commission("friday", _body("msg_b2d", person="Dana Reyes", what="send Dana the pitch deck",
                                                owner_seat="pm-dana"), card_filer=lambda **kw: "apr_new")
    assert body["card_id"] == "apr_new" and ledger.get(seed["id"])["status"] == "offered"


def test_friday_may_move_a_row_whose_card_it_filed(api):
    seed = _uncarded_intake_row()
    api.commission("friday", _body("msg_b2o", person="Dana Reyes", what="send Dana the deck", owner_seat="pm-dana"),
                   card_filer=lambda **kw: "apr_own")
    authors = {"apr_own": "friday"}
    code, _ = api.set_status("friday", {"id": seed["id"], "status": "handed"}, card_author=authors.get)
    assert code == 200 and ledger.get(seed["id"])["status"] == "handed"


def test_done_closes_the_pending_card_friday_filed(api):
    _, body = api.commission("friday", _body("msg_b3"), card_filer=lambda **kw: "apr_b3")
    closed = []
    code, out = api.set_status("friday", {"id": body["id"], "status": "dropped"},
                               card_closer=lambda cid, who, why: closed.append((cid, who)) or True)
    assert code == 200 and closed == [("apr_b3", "friday")] and out["card_closed"] is True


def test_same_ref_landing_mid_commission_files_no_second_card(api, monkeypatch):
    real = ledger.record
    def racing(**kw):
        real(**kw)            # the identical ref lands first
        return real(**kw)     # ours is then a no-op: new_evidence False
    monkeypatch.setattr(api.ledger, "record", racing)
    filed = []
    code, body = api.commission("friday", _body("msg_race"), card_filer=lambda **kw: filed.append(kw) or "apr_r")
    assert code == 200 and filed == []


def test_a_card_author_alone_does_not_grant_a_row(api):
    seed = _uncarded_intake_row(); ledger.mark_offered(seed["id"], "apr_forged")
    code, _ = api.set_status("friday", {"id": seed["id"], "status": "handed"}, card_author=lambda cid: "friday")
    assert code == 403   # no friday evidence on the row: a card claiming friday as author is not enough


# ---------------------------------------------------------------- second code review (PR #963)

def test_friday_cannot_close_an_intake_row_it_carded(api):
    seed = _uncarded_intake_row()
    api.commission("friday", _body("msg_s1", person="Dana Reyes", what="send Dana the deck", owner_seat="pm-dana"),
                   card_filer=lambda **kw: "apr_s1")
    authors = {"apr_s1": "friday"}
    for status in ("done", "dropped"):
        code, _ = api.set_status("friday", {"id": seed["id"], "status": status}, card_author=authors.get,
                                 card_closer=lambda *a: True)
        assert code == 403
    assert ledger.get(seed["id"])["status"] == "offered"


def test_held_card_on_an_attached_row_retries_and_stays_attached(api):
    seed = _uncarded_intake_row()
    def boom(**kw):
        raise RuntimeError("down")
    b = _body("msg_s2", person="Dana Reyes", what="send Dana the deck", owner_seat="pm-dana")
    c1, r1 = api.commission("friday", b, card_filer=boom)
    assert r1["attached"] is True and r1["card_id"] is None
    c2, r2 = api.commission("friday", b, card_filer=lambda **kw: "apr_s2")
    assert r2["attached"] is True and r2["card_id"] == "apr_s2" and r2["id"] == seed["id"]


def test_recarding_a_declined_row_keeps_the_old_card_findable(api):
    seed = _seed_intake_row(); ledger.mark_offered(seed["id"], "apr_old"); ledger.mark_declined(seed["id"])
    api.commission("friday", _body("msg_s3", person="Dana Reyes", what="send Dana the pitch deck",
                                   owner_seat="pm-dana"), card_filer=lambda **kw: "apr_new")
    log = ledger.attach_log(seed["id"])
    assert any(e["method"] == "recard" and e["source_ref"] == "card:apr_old" for e in log)


def test_status_calls_are_capped(api, monkeypatch):
    monkeypatch.setattr(api, "SET_STATUS_PER_DAY", 2)
    for _ in range(2):
        api.set_status("friday", {"id": "bad", "status": "done"})
    assert api.set_status("friday", {"id": "obl_000000000000", "status": "done"})[0] == 429


def test_dates_are_not_redacted_as_phones(api):
    ledger.record(person="Bo Chan", what="meet 2026-12-21 10:00 or 19.12.2026, ring 555 010 0199, 2026-12-22 555 123 4567",
                  direction="promised", source="message", source_ref="message:dt", excerpt="e")
    what = api.open_obligations("friday")[1]["obligations"][0]["what"]
    assert "2026-12-21 10:00" in what and "19.12.2026" in what and "555 010 0199" not in what
    assert "555 123 4567" not in what


def test_handed_on_a_row_friday_neither_filed_nor_carded_is_refused(api):
    seed = _seed_intake_row()
    code, _ = api.set_status("friday", {"id": seed["id"], "status": "handed"}, card_author=lambda cid: None)
    assert code == 403 and ledger.get(seed["id"])["status"] == "open"


def test_resending_the_same_ref_never_re_cards_a_declined_row(api):
    _, body = api.commission("friday", _body("msg_dec"), card_filer=lambda **kw: "apr_1")
    ledger.mark_declined(body["id"])
    filed = []
    code, b2 = api.commission("friday", _body("msg_dec"), card_filer=lambda **kw: filed.append(kw) or "apr_2")
    assert code == 200 and filed == [] and ledger.get(body["id"])["status"] == "declined"


# ---------------------------------------------------------------- code review round 4 (PR #963)

def test_a_resend_that_shares_our_card_does_not_withdraw_it(api):
    closed, inner = [], {}
    def filer_a(**kw):   # the same ref resent while the first call is still inside approval.py: same card id
        inner["b"] = api.commission("friday", _body("msg_race2"), card_filer=lambda **k: "apr_1",
                                    card_closer=lambda c, p, r: closed.append(c) or True)
        return "apr_1"
    code, body = api.commission("friday", _body("msg_race2"), card_filer=filer_a,
                                card_closer=lambda c, p, r: closed.append(c) or True)
    row = ledger.get(body["id"])
    assert closed == [] and code == 201 and row["status"] == "offered" and row["card_id"] == "apr_1"


def test_a_held_card_on_a_declined_row_says_to_use_a_new_ref(api):
    _, b1 = api.commission("friday", _body("msg_hd1"), card_filer=lambda **kw: "apr_1")
    ledger.mark_declined(b1["id"])
    code, b2 = api.commission("friday", _body("msg_hd2"), card_filer=lambda **kw: None)
    assert b2["id"] == b1["id"] and "new ref" in b2["note"] and "same ref" not in b2["note"]
    _, b3 = api.commission("friday", _body("msg_hd3"), card_filer=lambda **kw: "apr_3")
    assert b3["card_id"] == "apr_3" and ledger.get(b1["id"])["status"] == "offered"


def test_a_held_card_on_an_open_row_says_to_resend_the_same_ref(api):
    code, b = api.commission("friday", _body("msg_ho1"), card_filer=lambda **kw: None)
    assert "same ref" in b["note"]


def test_dash_grouped_phones_are_redacted(api):
    for s in ("ring 0171-12-34567", "ring 1234-56-7890"):
        assert "34567" not in api._redact(s) and "7890" not in api._redact(s)
    assert "2026-12-21" in api._redact("meet 2026-12-21")


def test_attached_keeps_its_value_on_a_resend(api):
    api.commission("friday", _body("msg_at1"), card_filer=lambda **kw: "apr_at")
    _, r1 = api.commission("friday", _body("msg_at2"), card_filer=lambda **kw: "apr_no")
    _, r2 = api.commission("friday", _body("msg_at2"), card_filer=lambda **kw: "apr_no")
    assert r1["attached"] is True and r2["attached"] is True and r1["id"] == r2["id"]
