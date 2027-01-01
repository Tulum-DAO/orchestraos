"""Ranking fixes a-d (gm GO msg_5902a39a): overdue decays, an inferred due caps at 3, money weighs only
as the owner's revenue (scaled by amount), and an ask of the owner weighs like his promise."""
import pytest

from accountability import briefs, ledger, stakes, stakes_extract as sx

NOW = 1_800_000_000
H = 3600


@pytest.fixture(autouse=True)
def db(tmp_path, monkeypatch):
    p = str(tmp_path / "acct" / "obligations.db")
    monkeypatch.setenv("ACCOUNTABILITY_DB", p)
    monkeypatch.setenv("OWNER_TZ", "America/New_York")
    return p


def item(**kw):
    base = {"relationship": "client", "direction": "promised", "blocked": "none", "due_source": "named_date",
            "due_at": NOW + 5 * H, "money_amount": None, "money_note": None, "money_kind": None, "what": "a job"}
    base.update(kw)
    return base


def score(it):
    return -stakes._rank_key(it, NOW)[0]


# a. overdue decays ------------------------------------------------------------------------------

@pytest.mark.parametrize("late_h,u", [(1, 5), (23, 5), (25, 4), (71, 4), (73, 3), (167, 3), (169, 2), (400, 2)])
def test_overdue_urgency_decays_with_lateness(late_h, u):
    assert stakes.urgency(item(due_at=NOW - late_h * H), NOW) == u


def test_due_today_outranks_two_weeks_overdue_same_stakes():
    assert score(item(due_at=NOW + 5 * H)) > score(item(due_at=NOW - 14 * 24 * H))


def test_upcoming_scale_unchanged():
    assert [stakes.urgency(item(due_at=NOW + h * H), NOW) for h in (1, 6, 24, 48)] == [5, 3, 2, 1]
    assert stakes.urgency(item(due_at=None), NOW) == 1


# b. an inferred due is a guess ------------------------------------------------------------------

def test_inferred_due_caps_at_3():
    assert stakes.urgency(item(due_source="relationship_default", due_at=NOW - 2 * H), NOW) == 3
    assert stakes.urgency(item(due_source="relationship_default", due_at=NOW + 1 * H), NOW) == 3
    assert stakes.urgency(item(due_source="named_date", due_at=NOW - 2 * H), NOW) == 5
    assert stakes.urgency(item(due_source="nudge", due_at=NOW - 2 * H), NOW) == 5


# c. revenue-only money, scaled -----------------------------------------------------------------

def test_price_mention_and_cost_weigh_nothing():
    assert stakes.money_weight(item(money_amount=5.0, money_note="money involved", money_kind="price_mention")) == 0
    assert stakes.money_weight(item(money_amount=12000.0, money_note="money involved", money_kind="cost")) == 0


@pytest.mark.parametrize("amt,w", [(None, 1), (400.0, 3), (999.0, 3), (1000.0, 5), (2000.0, 5), (9999.0, 5),
                                   (10000.0, 6), (50000.0, 6)])
def test_revenue_scales_by_amount(amt, w):
    assert stakes.money_weight(item(money_amount=amt, money_note="money involved", money_kind="revenue")) == w


def test_stand_in_until_money_kind_is_asked():
    # no money_kind yet: an invoice/fee/payment word in the note or title counts as revenue
    assert stakes.money_weight(item(money_amount=2000.0, money_note="invoices Nov + Dec")) == 5
    assert stakes.money_weight(item(money_amount=900.0, money_note="money involved",
                                    what="Send Kit the retainer invoice")) == 3
    assert stakes.money_weight(item(money_amount=1500.0, money_note="money involved",
                                    what="Collect the commission Kit owes")) == 5
    # a bare amount with no revenue word is not revenue
    assert stakes.money_weight(item(money_amount=5.0, money_note="money involved",
                                    what="Discuss the sub-$5 opt-in proof")) == 0
    # a revenue word with no money on the row at all is not money
    assert stakes.money_weight(item(what="Ask about the payment page design")) == 0
    # money going out is not revenue, even with an invoice word
    for what in ("Pay the vendor invoice", "I paid the deposit fee for the venue", "Split the rent fee"):
        assert stakes.money_weight(item(money_amount=3000.0, money_note="money involved", what=what)) == 0, what
    # revenue words need whole words: "payment page" / "deposition" / "commissioned mural" are not revenue
    for what in ("Fix the payment page checkout", "Send the deposition transcript", "Commissioned mural sketch"):
        assert stakes.money_weight(item(money_note="money involved", what=what)) == 0, what
    # Jev's answer wins over the stand-in
    assert stakes.money_weight(item(money_amount=2000.0, money_note="invoice", money_kind="price_mention")) == 0


# d. asked weighs like promised; owed stays 0 ----------------------------------------------------

def test_asked_weighs_like_promised_owed_does_not():
    assert score(item(direction="asked")) == score(item(direction="promised"))
    assert score(item(direction="owed")) < score(item(direction="asked"))


# the fixture gm set: money due today beats a long-overdue promise and a small price mention ------

def test_invoice_due_today_beats_long_overdue_and_price_mention():
    invoice = item(direction="asked", money_amount=2000.0, money_note="invoices Nov + Dec", due_at=NOW + 6 * H)
    stale_promise = item(due_at=NOW - 12 * 24 * H)
    price = item(money_amount=5.0, money_note="money involved", what="Discuss the sub-$5 opt-in proof",
                 due_at=NOW - 6 * 24 * H, due_source="shaw_promise")
    assert score(invoice) > score(price) > 0
    assert score(invoice) > score(stale_promise)


# plumbing: the column exists on an old register, the feed and briefs carry it --------------------

def test_money_kind_column_added_on_old_register(db):
    con = ledger.connect(db)
    con.executescript("CREATE TABLE IF NOT EXISTS stakes (obligation_id TEXT PRIMARY KEY, updated_at INTEGER NOT NULL);")
    con.close()
    con = stakes.connect(db)
    cols = {r[1] for r in con.execute("PRAGMA table_info(stakes)")}
    con.close()
    assert "money_kind" in cols
    stakes.put("obl_x", db, NOW, money_kind="revenue")
    assert stakes.get("obl_x", db)["money_kind"] == "revenue"


def _row(person="Sam Ortiz", what="send the invoice", direction="asked", ref="wa:1"):
    return ledger.record(person=person, what=what, direction=direction, source="intake:whatsapp",
                         source_ref=ref, ts=NOW - 3600, excerpt="the invoice please", sender=person)["id"]


def test_feed_carries_money_kind_and_ranks_by_it(db):
    a = _row(ref="wa:1")
    b = _row(person="Dana Reyes", what="talk through the rent budget", ref="wa:2")
    for oid in (a, b):
        stakes.put(oid, db, NOW, relationship="client", due_at=NOW + 6 * H, due_source="named_date",
                   money_amount=2000.0, money_note="money involved")
    stakes.put(a, db, NOW, money_kind="revenue")
    stakes.put(b, db, NOW, money_kind="price_mention")
    feed = stakes.tray_feed(NOW, db, horizon="all")
    assert [r["id"] for r in feed][:2] == [a, b]
    assert {r["id"]: r["money_kind"] for r in feed}[a] == "revenue"


# extraction: money_kind asked with money, re-extract only asks it on money rows -------------------

def _decide(kind="revenue", conf=0.9, money=0.9):
    seen = []

    def decide(state, qs):
        seen.append(set(qs))
        a = {"fyi": {"noul": 0.1}, "nudge": {"noul": 0.1}, "money": {"noul": money},
             "blocked": {"choice": "none", "confidence": 0.9},
             "money_kind": {"choice": kind, "confidence": conf},
             "relationship": {"choice": "client", "confidence": 0.9}}
        return {"answers": {k: v for k, v in a.items() if k in qs}}
    decide.seen = seen
    return decide


def test_extract_stores_money_kind_only_with_money(db):
    oid = _row()
    sx.run(_decide("revenue"), now=NOW, path=db, people=[])
    assert stakes.get(oid, db)["money_kind"] == "revenue"
    oid2 = _row(person="Kit Lomax", ref="wa:9")
    sx.run(_decide("revenue", money=0.1), now=NOW, path=db, people=[])
    assert stakes.get(oid2, db)["money_kind"] is None


def test_low_confidence_money_kind_left_null(db):
    oid = _row()
    sx.run(_decide("revenue", conf=0.4), now=NOW, path=db, people=[])
    assert stakes.get(oid, db)["money_kind"] is None


def test_run_money_kind_asks_only_money_rows_missing_it(db):
    money_row = _row(ref="wa:1")
    done_row = _row(person="Dana Reyes", ref="wa:2")
    plain_row = _row(person="Kit Lomax", what="book the call", ref="wa:3")
    stakes.put(money_row, db, NOW, money_note="money involved", money_amount=5.0)
    stakes.put(done_row, db, NOW, money_note="money involved", money_kind="revenue")
    stakes.put(plain_row, db, NOW, fyi=0)
    d = _decide("price_mention")
    counts = sx.run_money_kind(d, now=NOW, path=db)
    assert counts["rows"] == 1 and counts["price_mention"] == 1
    assert d.seen == [{"money_kind"}]
    assert stakes.get(money_row, db)["money_kind"] == "price_mention"
    assert stakes.get(done_row, db)["money_kind"] == "revenue"
    assert stakes.get(plain_row, db)["money_kind"] is None


def test_run_money_kind_skips_closed_rows(db):
    live = _row(ref="wa:1")
    closed = _row(person="Dana Reyes", ref="wa:2")
    for oid in (live, closed):
        stakes.put(oid, db, NOW, money_note="money involved", money_amount=900.0)
    ledger.mark_done(closed, db)
    counts = sx.run_money_kind(_decide("revenue"), now=NOW, path=db)
    assert counts["rows"] == 1
    assert stakes.get(live, db)["money_kind"] == "revenue"
    assert stakes.get(closed, db)["money_kind"] is None


@pytest.mark.parametrize("ans", [{"choice": "revenue", "confidence": None}, {"choice": "revenue", "confidence": ""},
                                 {"choice": "revenue", "confidence": "x"}, "revenue", None, {"choice": "income"}])
def test_odd_jev_money_kind_shapes_are_undecided_not_errors(db, ans):
    assert sx._money_kind({"money_kind": ans}) is None
    oid = _row()

    def decide(state, qs):
        return {"answers": {"fyi": {"noul": 0.1}, "nudge": {"noul": 0.1}, "money": {"noul": 0.9},
                            "blocked": {"choice": "person", "confidence": 0.9}, "money_kind": ans,
                            "relationship": {"choice": "client", "confidence": 0.9}}}
    assert sx.run(decide, now=NOW, path=db, people=[])["errors"] == 0
    got = stakes.get(oid, db)
    assert got["money_kind"] is None and got["blocked"] == "person" and got["money_note"] == "money involved"


def test_briefs_query_reads_money_kind(db):
    oid = _row()
    stakes.put(oid, db, NOW, relationship="client", due_at=NOW + 6 * H, due_source="named_date",
               money_amount=2000.0, money_note="money involved", money_kind="revenue")
    briefs.refresh(now=NOW, path=db, force=True)
    rev = briefs.get(ledger.person_key("Sam Ortiz"), path=db)["stakes_score"]
    stakes.put(oid, db, NOW, money_kind="price_mention")
    briefs.refresh(now=NOW, path=db, force=True)
    mention = briefs.get(ledger.person_key("Sam Ortiz"), path=db)["stakes_score"]
    assert rev - mention == 5 * stakes.urgency({"due_at": NOW + 6 * H, "due_source": "named_date"}, NOW)
