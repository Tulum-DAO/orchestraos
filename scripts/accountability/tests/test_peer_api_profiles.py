"""Register peer API, read profiles (congruence DEC-1797705195435238).

friday reads "Everything" (owner's answer on the read-scope card, read literally by gm): evidence excerpts, raw
items and every pending card's summary, each capped, under one response budget. Any other peer stays NARROW: the
PR 1 guarantee that no message text leaves. Postcall excerpts are released only for call recordings, fail closed,
and a deny-list wins.
"""
import json
import os
import sqlite3
import time

import pytest

from accountability import ledger

SENTINEL = "ZZ-SENTINEL-BODY-7731"
CALL_ID = "11111111-1111-4111-8111-111111111111"
FRAG_ID = "22222222-2222-4222-8222-222222222222"


@pytest.fixture(autouse=True)
def fence(tmp_path, monkeypatch):
    monkeypatch.setenv("ACCOUNTABILITY_DB", str(tmp_path / "acct" / "obligations.db"))
    monkeypatch.setenv("APPROVAL_DB_PATH", str(tmp_path / "approvals.db"))
    monkeypatch.setenv("NTFY_TOKEN_FILE", str(tmp_path / "no-such-ntfy-token"))
    monkeypatch.setenv("REGISTER_PEER_AUDIT_LOG", str(tmp_path / "audit.log"))
    monkeypatch.setenv("POCKET_RECORDINGS_DIR", str(tmp_path / "pocket"))
    monkeypatch.setenv("PEER_API_DENYLIST", str(tmp_path / "denylist.txt"))
    assert "/.orchestra/state/accountability/" not in os.environ["ACCOUNTABILITY_DB"]
    assert os.path.expanduser("~/pocket-recordings") != os.environ["POCKET_RECORDINGS_DIR"]
    assert not os.path.exists(os.environ["NTFY_TOKEN_FILE"])
    _recording(tmp_path, "2026-12-01-call", CALL_ID, "call-client")
    _recording(tmp_path, "2026-12-02-frag", FRAG_ID, "fragment")


def _recording(tmp_path, folder, rid, category):
    d = tmp_path / "pocket" / folder
    d.mkdir(parents=True, exist_ok=True)
    (d / "meta.json").write_text(json.dumps({"recording_id": rid, "title": f"title {SENTINEL}", "category": category,
                                             "share_token": SENTINEL, "source_link": SENTINEL}))
    return d


@pytest.fixture
def api(monkeypatch):
    from accountability import peer_api
    monkeypatch.setattr(peer_api, "PEERS", frozenset({"friday", "narrowbot"}))
    return peer_api


@pytest.fixture
def store(tmp_path):
    p = str(tmp_path / "intake-store.db")
    con = sqlite3.connect(p)
    con.executescript("""
      CREATE TABLE items (id TEXT PRIMARY KEY, source TEXT, thread TEXT, sender TEXT, from_me INTEGER,
        ts INTEGER, text TEXT, url TEXT, meta TEXT, source_id TEXT, summary TEXT, due TEXT, ingested_at INTEGER);
      CREATE TABLE classification (item_id TEXT, klass TEXT, confidence REAL, reason TEXT, stage TEXT,
        card_eligible INTEGER, classified_at INTEGER);
    """)
    now = int(time.time())
    con.execute("INSERT INTO items (id, source, thread, sender, from_me, ts, text, url, meta, source_id, summary)"
                " VALUES ('whatsapp:a','whatsapp',?, 'Dana', 0, ?, ?, ?, ?, ?, 'Dana asks for the deck')",
                (f"thread {SENTINEL}", now - 600, f"body {SENTINEL}", f"url {SENTINEL}", f"meta {SENTINEL}", f"sid {SENTINEL}"))
    con.execute("INSERT INTO items (id, source, sender, from_me, ts, text, summary) VALUES"
                " ('imessage:b','imessage','+1 555 010 0199',0,?,?,NULL)", (now - 900, "x" * 5000))
    con.execute("INSERT INTO classification VALUES ('whatsapp:a','client',0.9,?, 'jev', 1, ?)", (f"reason {SENTINEL}", now))
    con.commit(); con.close()
    return p


def _cards():
    return [{"id": "apr_other", "from_agent": "pm-other", "status": "pending", "created_at": "2026-12-19T09:00:00Z",
             "question": "Ship PR #94?", "summary": f"Decide by: today · If no answer: wait · Cost of waiting: none\n\n{SENTINEL}"},
            {"id": "apr_1", "from_agent": "intake-dev", "status": "pending", "created_at": "2026-12-19T10:00:00Z",
             "question": "Dana: want an agent to draft the deck?",
             "summary": f"Decide by: Mon · If no answer: nothing is sent · Cost of waiting: Dana waits\n\nShe wrote: {SENTINEL}"}]


def _seed(source="intake:whatsapp", ref="intake:whatsapp:a", excerpt=None, sender="Dana", what="send Dana the deck",
          person="Dana Reyes", category=None):
    return ledger.record(source_category=category, person=person, what=what, direction="promised", source=source, source_ref=ref,
                         excerpt=excerpt if excerpt is not None else f"I'll send it {SENTINEL}", sender=sender,
                         label="Call: secret title" if source.startswith("postcall") else None)


def _blob(x):
    return json.dumps(x, default=str)


def _ev(body, oid):
    return next(o for o in body["obligations"] if o["id"] == oid).get("evidence")


# ---------------------------------------------------------------- narrow keeps the PR 1 guarantee

def test_narrow_never_sees_text_anywhere(api, store):
    seed = _seed(); ledger.mark_offered(seed["id"], "apr_1")
    outs = [api.open_obligations("narrowbot"), api.pending_cards("narrowbot", cards_reader=_cards),
            api.ingest_summary("narrowbot", hours=24, store_path=store), api.obligation("narrowbot", seed["id"]),
            api.item("narrowbot", "whatsapp:a", store_path=store)]
    for code, body in outs:
        assert code == 200 and SENTINEL not in _blob(body)
    assert "evidence" not in api.obligation("narrowbot", seed["id"])[1]["obligation"]
    assert "text" not in api.item("narrowbot", "whatsapp:a", store_path=store)[1]["item"]


def test_unlisted_peer_defaults_to_narrow(api):
    assert api.profile_of("narrowbot") == "narrow" and api.profile_of("friday") == "full"
    with pytest.raises(TypeError):
        api.READ_PROFILE["narrowbot"] = "full"


# ---------------------------------------------------------------- full = "Everything", capped

def test_full_sees_intake_excerpt_without_source_ref(api):
    seed = _seed()
    code, body = api.open_obligations("friday")
    ev = _ev(body, seed["id"])
    assert SENTINEL in ev[0]["excerpt"] and "source_ref" not in ev[0] and "truncated" not in ev[0]
    assert "intake:whatsapp:a" not in _blob(body)


def test_full_excerpt_is_capped(api):
    seed = _seed(excerpt="y" * 5000)
    ev = api.obligation("friday", seed["id"])[1]["obligation"]["evidence"]
    assert len(ev[0]["excerpt"]) == 2000 and ev[0]["truncated"] is True


def test_contact_shaped_sender_is_dropped(api):
    seed = _seed(sender="+1 555 010 0199")
    ev = api.obligation("friday", seed["id"])[1]["obligation"]["evidence"]
    assert "sender" not in ev[0]


def test_postcall_call_excerpt_released_fragment_withheld(api):
    call = _seed(source="postcall", ref=f"pocket:{CALL_ID}#src_1", excerpt=f"call words {SENTINEL}", what="book the call",
                 category="call-client")
    frag = _seed(source="postcall", ref=f"pocket:{FRAG_ID}#src_1", excerpt=f"private words {SENTINEL}", what="think about it",
                 person="Lee Park", category="fragment")
    ec = api.obligation("friday", call["id"])[1]["obligation"]["evidence"][0]
    ef = api.obligation("friday", frag["id"])[1]["obligation"]["evidence"][0]
    assert SENTINEL in ec["excerpt"]
    assert ef["excerpt_withheld"] is True and "excerpt" not in ef and "label" not in ef


def test_unstamped_recording_is_withheld(api):
    seed = _seed(source="postcall", ref="pocket:99999999-9999-4999-8999-999999999999#src_1", what="unknown rec",
                 category=None)
    ev = api.obligation("friday", seed["id"])[1]["obligation"]["evidence"][0]
    assert ev["excerpt_withheld"] is True


def test_recategorised_call_drops_at_once(api, tmp_path):
    """Live half of the stricter rule: the stamp still says call, the recording's meta.json now says fragment."""
    seed = _seed(source="postcall", ref=f"pocket:{CALL_ID}#src_1", what="book the call", category="call-client")
    assert "excerpt" in api.obligation("friday", seed["id"])[1]["obligation"]["evidence"][0]
    time.sleep(0.01)
    meta = tmp_path / "pocket" / "2026-12-01-call" / "meta.json"
    m = json.loads(meta.read_text()); m["category"] = "fragment"; meta.write_text(json.dumps(m))
    os.utime(meta, (time.time() + 5, time.time() + 5))
    assert api.obligation("friday", seed["id"])[1]["obligation"]["evidence"][0]["excerpt_withheld"] is True


def test_stamped_call_with_no_live_recording_is_withheld(api):
    """Live half, missing: a call stamp on a recording no folder carries stays withheld."""
    seed = _seed(source="postcall", ref="pocket:99999999-9999-4999-8999-999999999999#src_1", what="gone rec",
                 category="call-external")
    assert api.obligation("friday", seed["id"])[1]["obligation"]["evidence"][0]["excerpt_withheld"] is True


def test_non_call_stamp_on_live_call_recording_is_withheld(api):
    """Stamp half: meta.json says call, the stamp says fragment; the stricter one wins."""
    seed = _seed(source="postcall", ref=f"pocket:{CALL_ID}#src_2", what="stamp says no", category="fragment")
    assert api.obligation("friday", seed["id"])[1]["obligation"]["evidence"][0]["excerpt_withheld"] is True


def test_any_non_call_copy_is_withheld(api, tmp_path):
    seed = _seed(source="postcall", ref=f"pocket:{CALL_ID}#src_3", what="two copies", category="call-client")
    _recording(tmp_path, "2026-12-03-copy", CALL_ID, "media")
    assert api.obligation("friday", seed["id"])[1]["obligation"]["evidence"][0]["excerpt_withheld"] is True


def test_denylisted_call_is_withheld(api, tmp_path):
    seed = _seed(source="postcall", ref=f"pocket:{CALL_ID}#src_1", what="book the call", category="call-client")
    (tmp_path / "denylist.txt").write_text(f"# owner said no\n{CALL_ID}\n")
    assert api.obligation("friday", seed["id"])[1]["obligation"]["evidence"][0]["excerpt_withheld"] is True


def test_other_sources_and_lookalikes_are_withheld(api):
    for i, src in enumerate(["fleet-mail", "runday", "due", "postcall_x", "intakefoo"]):
        seed = _seed(source=src, ref=f"{src}:{i}", what=f"thing number {i} to do", person=f"Person {i}")
        ev = api.obligation("friday", seed["id"])[1]["obligation"]["evidence"][0]
        assert ev["excerpt_withheld"] is True, src


def test_own_source_excerpt_is_released(api):
    seed = _seed(source="friday", ref="friday:msg_1", excerpt=f"my note {SENTINEL}", what="my own thing")
    assert SENTINEL in api.obligation("friday", seed["id"])[1]["obligation"]["evidence"][0]["excerpt"]


def test_list_shows_newest_three_and_count(api):
    seed = _seed()
    for i in range(4):
        ledger.record(person="Dana Reyes", what="send Dana the deck", direction="promised", source="intake:whatsapp",
                      source_ref=f"intake:whatsapp:more{i}", excerpt=f"follow up {i}", match_id=seed["id"], similar=False)
    o = next(o for o in api.open_obligations("friday")[1]["obligations"] if o["id"] == seed["id"])
    assert o["evidence_count"] == 5 and len(o["evidence"]) == 3


def test_response_budget_cuts_with_a_note(api, monkeypatch):
    monkeypatch.setattr(api, "RESPONSE_BUDGET", 2500)
    a = _seed(excerpt="a" * 2000, what="first long thing")
    b = _seed(ref="intake:whatsapp:b", excerpt="b" * 2000, what="second long thing entirely", person="Lee Park")
    code, body = api.open_obligations("friday")
    shown = sum(len(e.get("excerpt", "")) for o in body["obligations"] for e in o.get("evidence", []))
    assert shown <= 2500 and "budget" in body["note"]


def test_full_sees_every_card_with_summary(api):
    code, body = api.pending_cards("friday", cards_reader=_cards)
    ids = {c["id"]: c for c in body["cards"]}
    assert set(ids) == {"apr_other", "apr_1"} and SENTINEL in ids["apr_other"]["summary"]


def test_full_ingest_has_text_and_allowed_fields_only(api, store):
    code, body = api.ingest_summary("friday", hours=24, store_path=store)
    items = {i["id"]: i for i in body["items"]}
    assert SENTINEL in items["whatsapp:a"]["text"]
    assert len(items["imessage:b"]["text"]) == 2000 and items["imessage:b"]["truncated"] is True
    assert "sender" not in items["imessage:b"]
    for leak in ("thread", "url", "meta", "source_id", "reason"):
        assert f"{leak} {SENTINEL}" not in _blob(body)
    assert body["without_summary"] == 1


def test_full_item_and_unknown_ids(api, store):
    code, body = api.item("friday", "whatsapp:a", store_path=store)
    assert code == 200 and SENTINEL in body["item"]["text"] and f"url {SENTINEL}" not in _blob(body)
    assert api.item("friday", "nope", store_path=store)[0] == 404
    assert api.obligation("friday", "obl_nope")[0] == 404


def test_unknown_principal_is_403_before_404(api, store):
    assert api.obligation("stranger", "obl_nope")[0] == 403
    assert api.item("stranger", "nope", store_path=store)[0] == 403


def test_new_reads_count_toward_the_rate_limit(api, monkeypatch, store):
    monkeypatch.setattr(api, "READS_PER_HOUR", 2)
    seed = _seed()
    assert api.obligation("friday", seed["id"])[0] == 200
    assert api.item("friday", "whatsapp:a", store_path=store)[0] == 200
    assert api.obligation("friday", seed["id"])[0] == 429


def test_full_reads_are_audited_as_text_without_text(api):
    seed = _seed()
    api.obligation("friday", seed["id"])
    lines = [json.loads(l) for l in open(os.environ["REGISTER_PEER_AUDIT_LOG"])]
    assert lines[-1]["text"] is True and lines[-1]["profile"] == "full"
    assert SENTINEL not in open(os.environ["REGISTER_PEER_AUDIT_LOG"]).read()


@pytest.mark.parametrize("cat,released", [("call-external", True), ("call-client", True), ("pitch-inbound", True),
                                          ("fragment", False), ("media", False), ("ad", False), (None, False)])
def test_postcall_category_stamp_decides(api, cat, released):
    seed = _seed(source="postcall", ref=f"pocket:{CALL_ID}#src_9", excerpt=f"w {SENTINEL}", what="cat check",
                 category=cat)
    ev = api.obligation("friday", seed["id"])[1]["obligation"]["evidence"][0]
    assert ("excerpt" in ev) is released and (ev.get("excerpt_withheld") is True) is (not released)


# ---------------------------------------------------------------- code review (PR #966)

UPPER_ID = "AAAAAAAA-AAAA-4AAA-8AAA-AAAAAAAAAAAA"


def test_copies_that_differ_only_in_id_case_are_one_recording(api, tmp_path):
    _recording(tmp_path, "lower-call", UPPER_ID.lower(), "call-client")
    _recording(tmp_path, "upper-frag", UPPER_ID, "fragment")
    s = _seed(source="postcall", ref=f"pocket:{UPPER_ID}#src_1", excerpt=f"w {SENTINEL}", what="case split",
              category="call-client")
    ev = api.obligation("friday", s["id"])[1]["obligation"]["evidence"][0]
    assert ev.get("excerpt_withheld") is True and SENTINEL not in json.dumps(ev)


def test_a_recategorise_that_keeps_the_mtime_still_drops_at_once(api, tmp_path):
    s = _seed(source="postcall", ref=f"pocket:{CALL_ID}#src_1", what="mtime kept", category="call-client")
    assert "excerpt" in api.obligation("friday", s["id"])[1]["obligation"]["evidence"][0]
    meta = tmp_path / "pocket" / "2026-12-01-call" / "meta.json"
    st = os.stat(meta)
    m = json.loads(meta.read_text()); m["category"] = "fragment-xx"; meta.write_text(json.dumps(m))   # same length as call-client
    os.utime(meta, ns=(st.st_atime_ns, st.st_mtime_ns))
    assert api.obligation("friday", s["id"])[1]["obligation"]["evidence"][0].get("excerpt_withheld") is True


@pytest.mark.parametrize("content", ["[]", '"x"', '{"recording_id": 7}', '{"recording_id": "%s", "category": 5}' % CALL_ID])
def test_a_malformed_meta_json_fails_closed_without_breaking_reads(api, tmp_path, content):
    d = tmp_path / "pocket" / "weird"; d.mkdir(parents=True)
    (d / "meta.json").write_text(content)
    s = _seed(source="postcall", ref=f"pocket:{CALL_ID}#src_1", what="malformed", category="call-client")
    code, body = api.obligation("friday", s["id"])
    assert code == 200
    ev = body["obligation"]["evidence"][0]
    if "category" in content:   # a second copy of the call with a non-string category withholds it
        assert ev.get("excerpt_withheld") is True
    else:
        assert "excerpt" in ev


def test_card_summaries_spend_the_response_budget(api, monkeypatch):
    monkeypatch.setattr(api, "RESPONSE_BUDGET", 120)
    code, body = api.pending_cards("friday", cards_reader=_cards)
    shown = sum(len(c.get("summary", "")) for c in body["cards"])
    assert 0 < shown <= 120 and any("summary" not in c for c in body["cards"]) and "budget" in body["note"]


def test_ingest_items_spend_the_response_budget(api, store, monkeypatch):
    monkeypatch.setattr(api, "RESPONSE_BUDGET", 100)
    code, body = api.ingest_summary("friday", hours=24, store_path=store)
    shown = sum(len(i.get("text", "")) for i in body["items"])
    assert 0 < shown <= 100 and any("text" not in i for i in body["items"]) and "budget" in body["note"]
