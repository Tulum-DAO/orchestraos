"""One ledger for every writer (ARTURO-V3 P0.3): postcall, intake and the gateway each import a copy of this
package. These scenarios pin record/dedup/matching/merge behaviour so a copy that drifts, or a change that moves
any of it, shows up here. The same scenarios run against each runtime copy in the P0.3 harness; the row digest
below is the value they all produced on 2027-01-02. A deliberate behaviour change updates the digest in the same
PR and says why. Names come from fictional_names.txt (the repo is public)."""
import hashlib
import json
import sqlite3

import pytest

from accountability import ledger

NOW = 1798905600          # 2027-01-02 16:00Z
H = 3600
DAY = 86400
TAG = "parityfx"
ROW_DIGEST = "3450b6a2a1409e12"  # pragma: allowlist secret (a row digest, not a secret)


@pytest.fixture()
def db(tmp_path, monkeypatch):
    p = str(tmp_path / "acct" / "obligations.db")
    monkeypatch.setenv("ACCOUNTABILITY_DB", p)
    monkeypatch.setenv("OWNER_NAMES", "Pat Owner")
    monkeypatch.setenv("OWNER_TZ", "America/New_York")
    monkeypatch.setattr(ledger.time, "time", lambda: float(NOW))   # _set() stamps wall-clock updated_at
    return p


def _rec(db, **kw):
    kw.setdefault("now", NOW)
    return ledger.record(path=db, **kw)


def _scenarios(db):
    out = {}
    a = _rec(db, person="Dana Reyes", what="send the venue shortlist", direction="promised", source="intake:whatsapp",
             source_ref=f"{TAG}:1", ts=NOW - 3 * H, offer="want an agent to do it?", owning_agent="gm")
    out["new"] = a
    out["same_ref"] = _rec(db, person="Dana Reyes", what="send the venue shortlist", direction="promised",
                           source="intake:whatsapp", source_ref=f"{TAG}:1", ts=NOW - 3 * H)
    out["similar"] = _rec(db, person="Dana Reyes", what="send over the venue short list", direction="promised",
                          source="intake:whatsapp", source_ref=f"{TAG}:2", ts=NOW - 2 * H)
    out["bare_first_name"] = _rec(db, person="Dana", what="send the venue shortlist", direction="promised",
                                  source="intake:imessage", source_ref=f"{TAG}:3", ts=NOW - 2 * H)
    out["owed"] = _rec(db, person="Dana Reyes", what="send the venue shortlist", direction="owed",
                       source="intake:whatsapp", source_ref=f"{TAG}:4", ts=NOW - 2 * H)
    out["cross_source"] = _rec(db, person="Dana Reyes", what="send Dana the venue shortlist", direction="promised",
                               source="postcall:recording", source_ref=f"{TAG}:5", ts=NOW - H,
                               source_category="call-external")
    out["same_ref_other_source"] = _rec(db, person="Kit Lomax", what="something else entirely", direction="asked",
                                        source="postcall:recording", source_ref=f"{TAG}:2", ts=NOW - H)
    ledger.mark_done(a["id"], path=db)
    out["after_done"] = _rec(db, person="Dana Reyes", what="send the venue shortlist", direction="promised",
                             source="intake:whatsapp", source_ref=f"{TAG}:6", ts=NOW)
    out["repeat"] = _rec(db, person="Dana Reyes", what="send the venue shortlist", direction="promised",
                         source="intake:whatsapp", source_ref=f"{TAG}:7", ts=NOW + 20 * DAY)
    out["day_word"] = _rec(db, person="Sam Ortiz", what="send the deck tomorrow", direction="promised",
                           source="intake:imessage", source_ref=f"{TAG}:8", ts=NOW)
    k1 = _rec(db, person="Kit Lomax", what="call Kit about the contract", direction="promised",
              source="intake:imessage", source_ref=f"{TAG}:10", ts=NOW - 5 * H)
    k2 = _rec(db, person="Kit Lomax", what="ring Kit re the contract renewal", direction="promised",
              source="postcall:recording", source_ref=f"{TAG}:11", ts=NOW - 4 * H, similar=False)
    ledger.merge(k2["id"], k1["id"], now=NOW, path=db)
    out["merge"] = (k2["id"], k1["id"])
    m1 = _rec(db, person="Juno Petrov", what="draft the pricing memo", direction="promised", source="intake:imessage",
              source_ref=f"{TAG}:20", ts=NOW - 6 * H, offer="want an agent to do it?", owning_agent="gm")
    m2 = _rec(db, person="Juno Petrov", what="pricing memo draft for Juno", direction="promised",
              source="postcall:recording", source_ref=f"{TAG}:21", ts=NOW - 5 * H, similar=False)
    con = ledger.connect(db)
    try:
        with con:
            ledger.merge_in(con, m1["id"], m2["id"], NOW, keep_owner=True)
    finally:
        con.close()
    out["merge_in"] = (m1["id"], m2["id"])
    return out


def _by_id(db, oid):
    """Evidence in insertion order (ledger.evidence() sorts by sighting time)."""
    con = sqlite3.connect(db)
    try:
        return [r[0] for r in con.execute("SELECT source_ref FROM evidence WHERE obligation_id=? ORDER BY id", (oid,))]
    finally:
        con.close()


def _dump(db):
    con = sqlite3.connect(db)
    cols = [r[1] for r in con.execute("PRAGMA table_info(obligations)")]
    obl = [dict(zip(cols, r)) for r in con.execute("SELECT * FROM obligations ORDER BY id")]
    ev = con.execute("SELECT obligation_id, source, source_ref, sender, label, ts, excerpt, added_at, source_category"
                     " FROM evidence ORDER BY id").fetchall()
    al = con.execute("SELECT obligation_id, source, source_ref, method, score, at FROM attach_log ORDER BY id").fetchall()
    con.close()
    return {"obligations": obl, "evidence": [list(r) for r in ev], "attach_log": [list(r) for r in al]}


def test_every_writer_needs_merge_in():
    """postcall's offer grouping calls merge_in(keep_owner=True): a copy without it fails that writer."""
    assert callable(getattr(ledger, "merge_in", None))


def test_record_dedup_matching_and_merge_behave_as_pinned(db):
    s = _scenarios(db)
    assert s["same_ref"] == {"id": s["new"]["id"], "attached": False, "new_evidence": False}
    assert s["similar"]["id"] == s["new"]["id"] and s["similar"]["attached"]
    assert s["bare_first_name"]["id"] != s["new"]["id"]          # a bare first name never joins a full name
    assert s["owed"]["id"] != s["new"]["id"]                     # owed never joins promised
    assert s["cross_source"]["id"] == s["new"]["id"] and s["cross_source"]["attached"]
    # Known gap (P0.3 subcheck): evidence dedup is keyed on source_ref alone, so another source reusing a ref is
    # dropped and answered with the first row's id. Pinned so fixing it is a deliberate, visible change.
    assert s["same_ref_other_source"] == {"id": s["new"]["id"], "attached": False, "new_evidence": False}
    assert s["after_done"]["id"] != s["new"]["id"] and not s["after_done"]["attached"]   # done never absorbs
    assert s["repeat"]["id"] == s["after_done"]["id"] and s["repeat"]["attached"]
    dup, into = s["merge"]
    assert ledger.get(dup, path=db)["status"] == "dropped"
    assert [e["source_ref"] for e in ledger.evidence(into, path=db)] == [f"{TAG}:10", f"{TAG}:11"]
    assert "merged" in [a["method"] for a in ledger.attach_log(into, path=db)]
    dup, into = s["merge_in"]
    assert ledger.get(dup, path=db)["status"] == "dropped"
    # keep_owner: the target's own first sighting stays first, so its source still files the card
    assert _by_id(db, into) == [f"{TAG}:21", f"{TAG}:20"]


def test_the_rows_every_copy_writes_are_byte_identical(db):
    _scenarios(db)
    digest = hashlib.sha256(json.dumps(_dump(db), sort_keys=True, default=str).encode()).hexdigest()[:16]
    assert digest == ROW_DIGEST
