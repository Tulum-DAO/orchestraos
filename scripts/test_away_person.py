"""The Now tray's person rows and the person brief routes (contract now-tray v1.6, person briefs step 4).

  P1  obligations reach the tray as ONE row per person: the top 3 by stakes_score from accountability.briefs.ranked(3);
      type "person", id "person:<key with "-" for spaces>", title = headline, why verbatim, person, person_key,
      job_count = counts.jobs (never len(jobs): the brief's lists stop at 5), third_party; actions [open, snooze].
  P2  a card that is one of a shown person's jobs folds into the row: never a card item, never in "Cards waiting (N)",
      stacked with the card cap (#1023) and person_more; a snoozed row keeps its cards folded; a chat scope shows no
      person row and keeps those cards as cards.
  P3  snooze is the only act on a person id (every device); dismiss / done / less_like_this are refused (400).
  P4  GET /brief/<key> (any spelling) and POST /brief/<key>/seen, read scope, 404 when there is none.
  P5  no briefs module, or one that raises: the v1.5 tray exactly, and /brief answers 404.

accountability.briefs is intake-dev's (PR #1024), not on main: every test hands in a fake with ranked/get/seen, so
they pass with or without it. Synthetic people only.
"""
import copy
import json
import re
import sys
import types
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import away as A  # noqa: E402
from test_away import AWAY, C_NOW, _card_row, _fold, _ids, _it, _stuck_row, data, no_secrets  # noqa: E402,F401
import scripts.watch_gateway as G  # noqa: E402
from test_away_gateway import _call, _stuck_card, box  # noqa: E402,F401


@pytest.fixture(autouse=True)
def _fresh_ranked_cache():
    A.ranked_cache_clear()
    yield
    A.ranked_cache_clear()


def _key(spelling):
    return " ".join(re.sub(r"[^a-z0-9 ]", " ", str(spelling).lower()).split())


class FakeBriefs:
    """accountability.briefs' three calls over a dict of briefs (get resolves any spelling, as the real one does)."""

    def __init__(self, briefs):
        self.briefs = {b["person_key"]: copy.deepcopy(b) for b in briefs}     # seen() stamps its own copy
        self.seen_calls = []

    def ranked(self, limit=3):
        return sorted(self.briefs.values(), key=lambda b: -b["stakes_score"])[:limit]

    def get(self, person_key):
        return self.briefs.get(_key(person_key))

    def seen(self, person_key):
        b = self.get(person_key)
        self.seen_calls.append(person_key)
        if b is not None:
            b["last_seen_by_shaw_at"] = 1_800_000_000
        return b


class BrokenBriefs(FakeBriefs):
    def ranked(self, limit=3):
        raise RuntimeError("register locked")

    def get(self, person_key):
        raise RuntimeError("register locked")

    seen = get


def _brief(key, score, *, cards=(), jobs_total=None, why=None, third=None, person_id=None, rel="client",
           card_ids=None):
    name = key.title()
    jobs = [{"job_id": f"job_{key[:3]}{n:09d}", "deliverable": f"deliverable {n}", "owning_agent": "dev",
             "state": "needs_you", "due_at": None, "due_why": None, "row_ids": [f"obl_{key[:3]}{n}"], "card_id": c}
            for n, c in enumerate(cards)]
    if third:
        jobs[0]["third_party"] = third
    b = {"person_key": key, "display_name": name, "person_id": person_id, "relationship": rel,
         "relationship_source": "people_db", "stakes_score": score, "next_touch_at": None, "next_touch_kind": None,
         "headline": f"{name}: the pack · ready for you", "why": why or f"{rel} · due Thu · you promised on the Dec 29 call",
         "jobs": jobs, "only_you": [], "owed": [], "recent": [],
         "counts": {"promised": 3, "asked": 1, "owed": 0, "done_7d": 0,
                    "jobs": len(jobs) if jobs_total is None else jobs_total, "only_you": 0},
         "fingerprint": "f", "refreshed_at": int(C_NOW - 3600), "last_seen_by_shaw_at": None}
    if card_ids is not None:
        b["card_ids"] = card_ids
    return b


PEOPLE = [_brief("pat example", 44.0, cards=[None]), _brief("dana sample", 50.0), _brief("lee placeholder", 31.0),
          _brief("kim fixture", 38.0), _brief("ash demo", 12.0)]
AGENTS = [{"id": "dev", "state": "idle"}, {"id": "seat-b", "state": "working"}]


def _tray(d, cards=(), briefs=None, now=C_NOW, agents=AGENTS, **kw):
    kw.setdefault("min_away", AWAY)
    return A.tray(d, list(agents), list(cards), scan=no_secrets, now=now, briefs=briefs, **kw)


def _people(t):
    return [it for it in t["items"] if it["type"] == "person"]


# ---- P1 -----------------------------------------------------------------------------------------------------------

def test_five_people_with_obligations_are_three_person_rows_the_top_by_stakes(data):
    t = _tray(data, briefs=FakeBriefs(PEOPLE))
    rows = _people(t)
    assert [r["id"] for r in rows] == ["person:dana-sample", "person:pat-example", "person:kim-fixture"]
    assert t["count"] == 3 and _ids(t)[0] == "person:dana-sample"
    pat = rows[1]
    assert pat["section"] == "now" and pat["title"] == "Pat Example: the pack · ready for you"
    assert pat["why"] == "client · due Thu · you promised on the Dec 29 call"          # verbatim
    assert pat["person"] == {"id": "pat-example", "name": "Pat Example", "relationship": "client"}
    assert pat["person_key"] == "pat example" and pat["job_count"] == 1 and pat["third_party"] is None
    assert pat["actions"] == [
        {"id": "open", "label": "Open", "method": "GET", "path": "/brief/pat-example", "body": None},
        {"id": "snooze", "label": "Later", "method": "POST", "path": "/away/tray/act",
         "body": {"item_id": "person:pat-example", "action": "snooze", "until": "1h"}}]
    assert pat["score"] == 44 and pat["link"] == {"kind": "person", "id": "pat-example", "url": None}
    assert not any(k.startswith("_") for r in rows for k in r)


def test_job_count_is_counts_jobs_never_the_capped_list(data):
    b = _brief("pat example", 44.0, cards=["apr_j1", "apr_j2", "apr_j3", "apr_j4", "apr_j5"], jobs_total=48)
    row = _people(_tray(data, briefs=FakeBriefs([b])))[0]
    assert len(b["jobs"]) == 5 and row["job_count"] == 48


def test_the_person_id_and_third_party_come_from_the_brief(data):
    b = _brief("pat example", 44.0, cards=[None], person_id="p_pat", third="someone Tamsin mentioned")
    row = _people(_tray(data, briefs=FakeBriefs([b])))[0]
    assert row["person"]["id"] == "p_pat" and row["third_party"] == "someone Tamsin mentioned"


# ---- P2 -----------------------------------------------------------------------------------------------------------

def test_a_job_card_folds_into_its_person_row_and_is_absent_from_the_fold_count(data):
    pat = _brief("pat example", 44.0, cards=["apr_jstuck", "apr_jplain"])
    cards = [_stuck_row("apr_jstuck"), _card_row("apr_jplain"), _stuck_row("apr_other"), _card_row("apr_loose")]
    t = _tray(data, cards, briefs=FakeBriefs([pat]))
    assert "card:apr_jstuck" not in _ids(t) and "card:apr_jplain" not in _ids(t)
    assert "card:apr_other" in _ids(t) and "person:pat-example" in _ids(t)
    assert _fold(t)["card_fold"] == {"total": 1} and _fold(t)["title"] == "Cards waiting (1)"
    base = _tray(data, cards)                                      # no briefs: both are cards again
    assert "card:apr_jstuck" in _ids(base) and _fold(base)["card_fold"] == {"total": 2}


def test_the_job_fold_stacks_with_the_card_cap(data):
    """7 stuck cards, 2 of them jobs: 5 card items and no fold (without the rule: 5 items and a fold of 2)."""
    cards = [_stuck_row(f"apr_s{n}", created=C_NOW - 600 - n) for n in range(7)]
    pat = _brief("pat example", 44.0, cards=["apr_s0", "apr_s1"])
    t = _tray(data, cards, briefs=FakeBriefs([pat]))
    served = [i for i in _ids(t) if i.startswith("card:")]
    assert served and len(served) == 5 and not {"card:apr_s0", "card:apr_s1"} & set(served) and _fold(t) is None
    base = _tray(data, cards)
    assert len([i for i in _ids(base) if i.startswith("card:")]) == 5 and _fold(base)["card_fold"] == {"total": 2}


def test_an_uncapped_card_ids_list_on_the_brief_folds_too(data):
    pat = _brief("pat example", 44.0, cards=["apr_j1"], card_ids=["apr_j1", "apr_j9"])
    t = _tray(data, [_stuck_row("apr_j9"), _stuck_row("apr_j1")], briefs=FakeBriefs([pat]))
    assert [i for i in _ids(t) if i.startswith("card:")] == []


def test_a_card_of_a_person_below_the_top_three_stays_a_card(data):
    low = _brief("ash demo", 1.0, cards=["apr_low"])
    t = _tray(data, [_stuck_row("apr_low")], briefs=FakeBriefs(PEOPLE[:4] + [low]))
    assert "card:apr_low" in _ids(t) and "person:ash-demo" not in _ids(t)


def test_a_snoozed_person_row_keeps_its_cards_folded(data):
    pat = _brief("pat example", 44.0, cards=["apr_j1"])
    fb = FakeBriefs([pat])
    present = A.item_ids(data, AGENTS, [_stuck_row("apr_j1")], scan=no_secrets, now=C_NOW, min_away=AWAY, briefs=fb)
    A.record_act(data, "person:pat-example", "snooze", until="1h", now=C_NOW, present=present)
    t = _tray(data, [_stuck_row("apr_j1")], briefs=fb)
    assert _ids(t) == []


def test_a_chat_scope_shows_no_person_row_and_keeps_the_job_cards(data):
    pat = _brief("pat example", 44.0, cards=["apr_j1"])
    t = _tray(data, [_stuck_row("apr_j1")], briefs=FakeBriefs([pat]), agent="dev")
    assert _ids(t) == ["card:apr_j1"]


def test_a_person_row_counts_toward_the_per_person_cap(data):
    pat = _brief("pat example", 44.0, person_id="p_pat")
    extra = [_it("meeting:m1", 30, person="p_pat"), _it("obligation:o1", 20, person="p_pat")]
    t = _tray(data, briefs=FakeBriefs([pat]), extra_items=extra)
    assert _ids(t) == ["person:pat-example", "meeting:m1", "person_more:p_pat"]
    assert t["items"][-1]["more"] == {"total": 1, "item_ids": ["obligation:o1"]}


# ---- P3 -----------------------------------------------------------------------------------------------------------

def test_a_person_row_takes_snooze(data):
    fb = FakeBriefs(PEOPLE)
    present = A.item_ids(data, AGENTS, [], scan=no_secrets, now=C_NOW, min_away=AWAY, briefs=fb)
    assert {"person:dana-sample", "person:pat-example", "person:kim-fixture"} <= present
    got = A.record_act(data, "person:pat-example", "snooze", until="1h", now=C_NOW, present=present)
    assert got["state"] == "snoozed"
    assert "person:pat-example" not in _ids(_tray(data, briefs=fb))
    assert "person:pat-example" in _ids(_tray(data, briefs=fb, now=C_NOW + 7200))      # back when the snooze ends
    # one not in the top 3 is gone (nothing stored), as any item that left the tray
    assert A.record_act(data, "person:ash-demo", "snooze", until="1h", now=C_NOW, present=present)["state"] == "gone"


@pytest.mark.parametrize("action", ["dismiss", "done", "less_like_this", "accept_offer"])
def test_a_person_row_refuses_every_act_but_snooze(data, action):
    """review #1033 r1: the id never changes, so a hiding act would hide that person (and the job cards folded under
    the row) from Home for good. The contract offers open + snooze only."""
    fb = FakeBriefs(PEOPLE)
    present = A.item_ids(data, AGENTS, [], scan=no_secrets, now=C_NOW, min_away=AWAY, briefs=fb)
    with pytest.raises(ValueError, match="snooze only"):
        A.record_act(data, "person:pat-example", action, now=C_NOW, present=present)
    assert not (data / "state" / "away-tray-acts.json").exists()
    assert "person:pat-example" in _ids(_tray(data, briefs=fb))


def test_a_person_row_hidden_for_good_folds_none_of_its_cards(data):
    """An act that hides the row for good (stored before the snooze-only rule, or by any later path) never swallows
    the person's cards: they are card items again."""
    pat = _brief("pat example", 44.0, cards=["apr_j1"])
    fb = FakeBriefs([pat])
    (data / "state" / "away-tray-acts.json").write_text(json.dumps(
        {"person:pat-example": {"action": "dismiss", "state": "dismissed", "at": A.iso(C_NOW - 60), "device": None}}))
    t = _tray(data, [_stuck_row("apr_j1")], briefs=fb)
    assert _ids(t) == ["card:apr_j1"]


def test_a_person_id_is_a_known_item_type():
    assert "person" in A.ITEM_TYPES and A._ITEM_ID.match("person:pat-example")
    assert A.person_slug("rowan  example") == "rowan-example" and A.person_slug("5551234567") == "5551234567"


# ---- P5 (module level) --------------------------------------------------------------------------------------------

def test_no_briefs_or_a_failing_briefs_is_the_v15_tray_exactly(data):
    cards = [_stuck_row("apr_j1"), _card_row("apr_plain")]
    base = _tray(data, cards)
    assert _tray(data, cards, briefs=None) == base
    assert _tray(data, cards, briefs=BrokenBriefs(PEOPLE)) == base
    assert "card:apr_j1" in _ids(base) and not _people(base)


# ---- through the gateway ------------------------------------------------------------------------------------------

def _with(monkeypatch, fb):
    monkeypatch.setattr(G, "_tray_briefs", lambda: fb)
    return fb


def test_the_brief_routes_declare_read_and_refuse_anonymous(box, monkeypatch):
    _with(monkeypatch, FakeBriefs(PEOPLE))
    assert G.ROUTE_SCOPES[("GET", "/brief/{person_key}")] == "read"
    assert G.ROUTE_SCOPES[("POST", "/brief/{person_key}/seen")] == "read"
    assert _call(box, "GET", "/brief/pat-example", token=None)[0] == 401
    assert _call(box, "POST", "/brief/pat-example/seen", token=None)[0] == 401


def test_get_brief_accepts_any_spelling_and_is_read_only(box, monkeypatch):
    fb = _with(monkeypatch, FakeBriefs(PEOPLE))
    for spelling in ("pat-example", "Pat%20Example", "pat%20example"):
        status, got = _call(box, "GET", f"/brief/{spelling}", token="dev")
        assert status == 200 and got["ok"] and got["person_key"] == "pat example", spelling
        assert got["counts"]["jobs"] == 1 and got["last_seen_by_shaw_at"] is None
    assert fb.seen_calls == []
    status, got = _call(box, "GET", "/brief/nobody-here")
    assert status == 404 and got["ok"] is False and got["error"]
    assert _call(box, "GET", "/brief/-x")[0] == 400


def test_post_seen_stamps_last_seen_and_returns_the_brief(box, monkeypatch):
    fb = _with(monkeypatch, FakeBriefs(PEOPLE))
    G._tray_fp["at"] = 123.0
    status, got = _call(box, "POST", "/brief/Pat%20Example/seen", token="dev")
    assert status == 200 and got["person_key"] == "pat example" and got["last_seen_by_shaw_at"] == 1_800_000_000
    assert fb.seen_calls == ["Pat Example"] and G._tray_fp["at"] == 0.0
    assert _call(box, "POST", "/brief/nobody-here/seen")[0] == 404


def test_the_gateway_tray_serves_person_rows_and_takes_acts_on_them(box, monkeypatch):
    _with(monkeypatch, FakeBriefs(PEOPLE))
    rid = _stuck_card()
    t = _call(box, "GET", "/away/tray", token="dev")[1]
    assert [i["id"] for i in t["items"] if i["type"] == "person"] == [
        "person:dana-sample", "person:pat-example", "person:kim-fixture"]
    assert f"card:{rid}" in [i["id"] for i in t["items"]]
    status, got = _call(box, "POST", "/away/tray/act", token="dev",
                        body={"item_id": "person:pat-example", "action": "dismiss"})
    assert status == 400 and "snooze only" in got["error"]
    assert not (box["data"] / "state" / "away-tray-acts.json").exists()
    status, got = _call(box, "POST", "/away/tray/act", token="dev",
                        body={"item_id": "person:pat-example", "action": "snooze", "until": "1h"})
    assert status == 200 and got["state"] == "snoozed"
    for token in ("dev", "fleet"):
        assert "person:pat-example" not in [i["id"] for i in _call(box, "GET", "/away/tray", token=token)[1]["items"]]


def test_the_gateway_folds_a_job_card_into_its_person_row(box, monkeypatch):
    rid, other = _stuck_card(), _stuck_card("dev2", "Other?")
    _with(monkeypatch, FakeBriefs([_brief("pat example", 44.0, cards=[rid])]))
    ids = [i["id"] for i in _call(box, "GET", "/away/tray")[1]["items"]]
    assert "person:pat-example" in ids and f"card:{rid}" not in ids and f"card:{other}" in ids


def test_a_missing_briefs_module_is_the_v15_tray_and_brief_is_404(box, monkeypatch):
    rid = _stuck_card()
    base = _call(box, "GET", "/away/tray")[1]
    monkeypatch.setenv("ORCHESTRA_TRAY_BRIEFS", "1")
    _briefs_missing(monkeypatch)
    assert G._tray_briefs() is None
    got = _call(box, "GET", "/away/tray")[1]
    assert [i["id"] for i in got["items"]] == [i["id"] for i in base["items"]] == [f"card:{rid}"]
    status, body = _call(box, "GET", "/brief/pat-example")
    assert status == 404 and body == {"ok": False, "error": "person briefs are not available"}
    assert _call(box, "POST", "/brief/pat-example/seen")[0] == 404


def _briefs_missing(monkeypatch):
    """`from accountability import briefs` fails, as on main before #1024, even when a real or fake briefs was imported
    earlier in the session: the package attribute goes too (review #1033 r1), and the sys.modules entry is None."""
    import accountability
    monkeypatch.delattr(accountability, "briefs", raising=False)
    monkeypatch.setitem(sys.modules, "accountability.briefs", None)


def test_the_missing_module_holds_after_a_briefs_was_imported_first(box, monkeypatch):
    fake = types.ModuleType("accountability.briefs")
    fake.ranked, fake.get, fake.seen = (lambda limit=3: []), (lambda key: None), (lambda key: None)
    import accountability
    monkeypatch.setattr(accountability, "briefs", fake, raising=False)      # as after an import of the real one
    monkeypatch.setitem(sys.modules, "accountability.briefs", fake)
    monkeypatch.setenv("ORCHESTRA_TRAY_BRIEFS", "1")
    assert G._tray_briefs() is fake
    _briefs_missing(monkeypatch)
    assert G._tray_briefs() is None


def test_a_briefs_module_is_used_only_with_ranked_get_and_seen_and_never_under_tests_by_default(box, monkeypatch):
    fake = types.ModuleType("accountability.briefs")
    fake.ranked, fake.get, fake.seen = (lambda limit=3: []), (lambda key: None), (lambda key: None)
    import accountability
    monkeypatch.setattr(accountability, "briefs", fake, raising=False)
    monkeypatch.setitem(sys.modules, "accountability.briefs", fake)
    assert G._tray_briefs() is None                                          # conftest: ORCHESTRA_TRAY_BRIEFS=0
    monkeypatch.setenv("ORCHESTRA_TRAY_BRIEFS", "1")
    assert G._tray_briefs() is fake
    del fake.seen
    assert G._tray_briefs() is None                                          # no seen: not the locked shape


def test_a_briefs_that_raises_is_the_v15_tray_and_brief_is_404(box, monkeypatch):
    rid = _stuck_card()
    _with(monkeypatch, BrokenBriefs(PEOPLE))
    assert [i["id"] for i in _call(box, "GET", "/away/tray")[1]["items"]] == [f"card:{rid}"]
    assert _call(box, "GET", "/brief/pat-example")[0] == 404
    assert _call(box, "POST", "/brief/pat-example/seen")[0] == 404


# ---- review #1033 r1: malformed briefs, the ranked cache, the secret scan -------------------------------------------

class CountingBriefs(FakeBriefs):
    def __init__(self, briefs):
        super().__init__(briefs)
        self.ranked_calls = 0

    def ranked(self, limit=3):
        self.ranked_calls += 1
        return super().ranked(limit)


def test_a_malformed_brief_is_dropped_alone_and_never_fails_the_tray(data):
    good = _brief("pat example", 44.0, cards=["apr_j1"])
    bad_cards = dict(_brief("dana sample", 50.0), card_ids=[["not", "hashable"], {"x": 1}, "apr_j2"])
    bad_at = dict(_brief("kim fixture", 38.0), refreshed_at="yesterday", counts="many", headline=7)
    bad_jobs = dict(_brief("lee placeholder", 31.0), jobs=5)
    fb = FakeBriefs([good, bad_cards, bad_at, bad_jobs])
    A.record_look(data, "foreground", now=C_NOW - 100)       # a last look: "new" compares each row's time with it
    t = _tray(data, [_stuck_row("apr_j1"), _stuck_row("apr_j2")], briefs=fb)
    rows = {r["id"]: r for r in _people(t)}
    assert rows["person:kim-fixture"]["new"] is False and rows["person:pat-example"]["new"] is False
    assert set(rows) == {"person:dana-sample", "person:pat-example", "person:kim-fixture"}
    assert rows["person:kim-fixture"]["title"] == "Kim Fixture" and rows["person:kim-fixture"]["job_count"] == 0
    assert "card:apr_j1" not in _ids(t) and "card:apr_j2" not in _ids(t)          # strings in card_ids still fold
    fb2 = FakeBriefs([good, bad_jobs])
    fb2.briefs["lee placeholder"]["stakes_score"] = 99.0
    t = _tray(data, [_stuck_row("apr_j1")], briefs=fb2)
    assert [r["id"] for r in _people(t)] == ["person:pat-example"]                # the bad one alone is dropped


def test_a_malformed_brief_through_the_gateway_is_a_200(box, monkeypatch):
    _with(monkeypatch, FakeBriefs([dict(_brief("pat example", 44.0), card_ids=[[1]], refreshed_at={}, jobs="x",
                                        counts=None, person_key="pat example")]))
    status, t = _call(box, "GET", "/away/tray")
    assert status == 200 and t["ok"]


def test_a_chat_scoped_build_never_reads_the_register(data):
    fb = CountingBriefs(PEOPLE)
    _tray(data, [_stuck_row("apr_j1", agent="dev")], briefs=fb, agent="dev")
    assert fb.ranked_calls == 0


def test_ranked_is_read_once_per_window_and_the_peek_agrees_with_a_real_read(data, monkeypatch):
    fb = CountingBriefs([_brief("pat example", 44.0, cards=["apr_j1"])])
    cards = [_stuck_row("apr_j1"), _stuck_row("apr_x")]
    real = _tray(data, cards, briefs=fb)
    peek = _tray(data, cards, briefs=fb, card_reads=False)
    A.item_ids(data, AGENTS, cards, scan=no_secrets, now=C_NOW, min_away=AWAY, briefs=fb)
    A.person_items(data, AGENTS, cards, "pat-example", scan=no_secrets, now=C_NOW, min_away=AWAY, briefs=fb)
    assert fb.ranked_calls == 1 and A.fingerprint(real) == A.fingerprint(peek) and _ids(real) == _ids(peek)
    later = A.time.monotonic() + A.RANKED_CACHE_S + 1.0     # past the window on any host (monotonic counts from boot)
    monkeypatch.setattr(A.time, "monotonic", lambda: later)
    _tray(data, cards, briefs=fb)
    assert fb.ranked_calls == 2                                                    # the window passed: read again


def test_a_ranked_read_that_a_clear_overtakes_is_served_but_never_cached(data):
    """seen() clears the cache while a slow ranked() is running: that older result must not be written back."""
    class ClearedMidCall(CountingBriefs):
        def ranked(self, limit=3):
            got = super().ranked(limit)
            if self.ranked_calls == 1:
                A.ranked_cache_clear()                     # POST /brief/<key>/seen lands during the first call
            return got
    fb = ClearedMidCall([_brief("pat example", 44.0, cards=["apr_j1"])])
    cards = [_stuck_row("apr_j1")]
    assert _people(_tray(data, cards, briefs=fb))                                  # the first build still has its row
    _tray(data, cards, briefs=fb)
    assert fb.ranked_calls == 2                                                    # not cached: read again
    _tray(data, cards, briefs=fb)
    assert fb.ranked_calls == 2                                                    # the clean read was cached


def test_post_seen_clears_the_ranked_cache(box, monkeypatch):
    fb = _with(monkeypatch, CountingBriefs(PEOPLE))
    _call(box, "GET", "/away/tray")
    _call(box, "GET", "/away/tray")
    assert fb.ranked_calls == 1
    _call(box, "POST", "/brief/pat-example/seen")
    _call(box, "GET", "/away/tray")
    assert fb.ranked_calls == 2


def test_every_person_row_text_goes_through_the_secret_scan(data):
    b = _brief("pat example", 44.0, cards=[None], third="someone sk-SECRET mentioned")
    b.update(why="client · token sk-SECRET", display_name="Pat sk-SECRET", headline="sk-SECRET headline")
    flag = lambda raw: "secret" if b"sk-SECRET" in raw else None   # noqa: E731
    row = _people(A.tray(data, AGENTS, [], scan=flag, now=C_NOW, min_away=AWAY, briefs=FakeBriefs([b])))[0]
    blob = json.dumps(row)
    assert "sk-SECRET" not in blob
    assert row["person"]["name"] == "pat example" and row["why"] == "" and row["third_party"] is None
