"""#1024 review round 1 (codex BLOCKs): undo, alias graph, never-merge, placement, backups, seen/get, fingerprint."""
import os
import sqlite3

import pytest

from accountability import briefs, ledger, persons

NOW = 1798790400  # 2027-01-01 05:00Z

PEOPLE = [
    {"id": "p_dana", "name": "Dana Reyes", "aliases": ["Dana", "Dana Reyz"], "relationship": "client"},
    {"id": "p_so", "name": "Sam Ortiz", "aliases": [], "relationship": "prospect"},
]


@pytest.fixture(autouse=True)
def db(tmp_path, monkeypatch):
    p = str(tmp_path / "acct" / "obligations.db")
    monkeypatch.setenv("ACCOUNTABILITY_DB", p)
    monkeypatch.setenv("OWNER_TZ", "America/New_York")
    monkeypatch.setenv("OWNER_NAMES", "Pat Owner")
    persons.reset_cache()
    yield p
    persons.reset_cache()


def _row(person, what, ref, direction="promised"):
    return ledger.record(person=person, what=what, direction=direction, source="postcall",
                         source_ref=ref, ts=NOW - 3600, now=NOW - 3600, similar=False)["id"]


def _key_prop(alias, key, display):
    return {"keys": {"high": [{"alias_key": alias, "person_key": key, "display": display, "rule": "forced"}]},
            "rows": {}}


def _row_prop(oid, old_key, new_key, new_person, rule="forced"):
    return {"keys": {}, "rows": {"high": [{"obligation_id": oid, "old_key": old_key, "new_key": new_key,
                                           "new_person": new_person, "rule": rule}]}}


def _q(db, sql, *args):
    con = sqlite3.connect(db)
    try:
        return con.execute(sql, args).fetchall()
    finally:
        con.close()


def _apply(db, prop):
    return persons.apply(prop, ("high",), path=db, now=NOW, take_backup=False)


# --- undo ---

def test_undo_is_not_reversed_by_the_next_reapply(db):
    oid = _row("Dana", "send deck", "pocket:r1#a")
    persons.apply(persons.propose(db, people=PEOPLE, speakers={}), ("high",), path=db, now=NOW, take_backup=False)
    assert ledger.get(oid)["person"] == "Dana Reyes"
    assert persons.undo(oid, db)
    assert persons.reapply_aliases(db, now=NOW + 60) == 0
    assert _q(db, "SELECT person_key FROM obligations WHERE id=?", oid) == [("dana",)]


def test_undo_restores_the_placement_the_rewrite_replaced(db):
    a = _row(ledger.UNKNOWN_PERSON, "intro the insurance agent", "pocket:solo#a")
    _row("Dana Reyes", "send deck", "pocket:r1#a")
    persons.apply(persons.propose(db, people=PEOPLE, speakers={"solo": ["Dana Reyes"]}), ("high", "medium"),
                  path=db, now=NOW, take_backup=False)
    assert _q(db, "SELECT via_key FROM person_placement WHERE obligation_id=?", a) == [("dana reyes",)]
    _apply(db, _row_prop(a, "dana reyes", "sam ortiz", "Sam Ortiz"))
    assert persons.undo(a, db)
    assert _q(db, "SELECT via_key FROM person_placement WHERE obligation_id=?", a) == [("dana reyes",)]


def test_undo_restores_the_queue_entry_the_rewrite_removed(db):
    b = _row(ledger.UNKNOWN_PERSON, "send the rates", "pocket:group#a")
    persons.apply(persons.propose(db, people=PEOPLE, speakers={"group": []}), ("high",), path=db, now=NOW,
                  take_backup=False)
    assert _q(db, "SELECT obligation_id FROM unattributed_queue") == [(b,)]
    _apply(db, _row_prop(b, ledger.raw_key(ledger.UNKNOWN_PERSON), "dana reyes", "Dana Reyes", rule="shaw"))
    assert _q(db, "SELECT obligation_id FROM unattributed_queue") == []
    assert persons.undo(b, db)
    assert _q(db, "SELECT obligation_id, tried FROM unattributed_queue") == [(b, "context")]


def test_undo_refuses_when_the_row_moved_since(db):
    oid = _row("Dana", "send deck", "pocket:r1#a")
    _apply(db, _key_prop("dana", "dana reyes", "Dana Reyes"))
    con = sqlite3.connect(db)
    with con:   # another writer moved it after the alias rewrite
        con.execute("UPDATE obligations SET person='Sam Ortiz', person_key='sam ortiz' WHERE id=?", (oid,))
    con.close()
    assert not persons.undo(oid, db)
    assert _q(db, "SELECT person_key FROM obligations WHERE id=?", oid) == [("sam ortiz",)]


# --- the alias graph ---

def test_alias_chains_resolve_to_the_root(db):
    a = _row("Dee", "send deck", "pocket:r1#a")
    _apply(db, _key_prop("dee", "dana", "Dana"))
    _apply(db, _key_prop("dana", "dana reyes", "Dana Reyes"))
    assert persons.alias_map(db) == {"dee": "dana reyes", "dana": "dana reyes"}   # resolved to the root
    assert ledger.person_key("Dee") == "dana reyes"
    assert _q(db, "SELECT person_key FROM obligations WHERE id=?", a) == [("dana reyes",)]


def test_an_alias_that_would_close_a_cycle_is_refused(db):
    _row("Dana", "send deck", "pocket:r1#a")
    _apply(db, _key_prop("dana", "dana reyes", "Dana Reyes"))
    out = _apply(db, _key_prop("dana reyes", "dana", "Dana"))
    assert out["aliases"] == 0
    assert dict(_q(db, "SELECT alias_key, person_key FROM person_alias")) == {"dana": "dana reyes"}
    assert persons.reapply_aliases(db, now=NOW + 60) == 0


def test_person_key_follows_a_chain_already_in_the_table(db):
    persons.ensure(ledger.connect(db))
    con = sqlite3.connect(db)
    with con:   # rows written before flattening existed: a -> b -> c, and a stray cycle x <-> y
        con.executemany("INSERT INTO person_alias VALUES (?,?,?,NULL,'old',1)",
                        [("a", "b", "B"), ("b", "c", "C"), ("x", "y", "Y"), ("y", "x", "X")])
    con.close()
    persons.reset_cache()
    assert ledger.person_key("a") == "c"
    assert ledger.person_key("x") in ("x", "y")   # a cycle resolves somewhere, never loops


# --- never-merge ---

def test_never_merge_added_by_another_process_is_seen_by_a_running_apply(db):
    oid = _row("Sam Okafor", "book the villa tour", "pocket:r2#a")
    assert not persons._never("sam okafor", "sam ortiz")   # a long-running process has looked once
    con = sqlite3.connect(db)
    persons.ensure(con)
    with con:   # another process (the CLI) records the pair
        con.execute("INSERT INTO person_never_merge (a_key, b_key, at) VALUES ('sam okafor','sam ortiz',1)")
    con.close()
    _apply(db, _key_prop("sam okafor", "sam ortiz", "Sam Ortiz"))
    assert _q(db, "SELECT person_key FROM obligations WHERE id=?", oid) == [("sam okafor",)]


def test_reapply_honours_never_merge(db):
    oid = _row("Sam Okafor", "book the villa tour", "pocket:r2#a")
    con = sqlite3.connect(db)
    persons.ensure(con)
    with con:
        con.execute("INSERT INTO person_never_merge (a_key, b_key, at) VALUES ('sam okafor','sam ortiz',1)")
        con.execute("INSERT INTO person_alias VALUES ('sam okafor','sam ortiz','Sam Ortiz',NULL,'old',1)")
    con.close()
    assert persons.reapply_aliases(db, now=NOW) == 0
    assert _q(db, "SELECT person_key FROM obligations WHERE id=?", oid) == [("sam okafor",)]


# --- placement ---

def test_a_stale_row_proposal_writes_no_placement(db):
    a = _row(ledger.UNKNOWN_PERSON, "intro the insurance agent", "pocket:solo#a")
    prop = persons.propose(db, people=PEOPLE, speakers={"solo": ["Dana Reyes"]})
    con = sqlite3.connect(db)
    with con:   # resolved by another writer after the proposal was made
        con.execute("UPDATE obligations SET person='Sam Ortiz', person_key='sam ortiz' WHERE id=?", (a,))
    con.close()
    persons.apply(prop, ("high", "medium"), path=db, now=NOW, take_backup=False)
    assert _q(db, "SELECT * FROM person_placement WHERE obligation_id=?", a) == []
    assert _q(db, "SELECT person_key FROM obligations WHERE id=?", a) == [("sam ortiz",)]


# --- backups ---

def test_two_backups_in_one_second_do_not_overwrite_each_other(db):
    _row("Dana", "send deck", "pocket:r1#a")
    one = persons.backup(db)
    two = persons.backup(db)
    assert one != two and os.path.exists(one) and os.path.exists(two)


# --- owner names come from config, not code ---

def test_owner_names_come_from_the_environment(monkeypatch):
    monkeypatch.setenv("OWNER_NAMES", "Pat Owner,Patricia Owner")
    keys = persons._owner_keys()
    assert {"pat owner", "patricia owner", "you", "me"} <= keys
    monkeypatch.setenv("OWNER_NAMES", "")
    with pytest.raises(RuntimeError):   # fail closed: never treat the owner as a counterpart
        persons._owner_keys()


# --- the HTTP paths: get / seen ---

def test_seen_and_get_never_open_the_migrating_connection(db, monkeypatch):
    _row("Dana Reyes", "send deck", "pocket:r1#a")
    briefs.refresh(NOW, db, people=PEOPLE, ics="")

    def boom(*a, **k):
        raise AssertionError("HTTP path must not run schema/migrations")
    monkeypatch.setattr(briefs, "connect", boom)
    assert briefs.get("Dana Reyes", db)["display_name"] == "Dana Reyes"
    assert briefs.seen("nobody at all", db, now=NOW + 60) is None
    assert briefs.seen("Dana Reyes", db, now=NOW + 60)["last_seen_by_shaw_at"] == NOW + 60


def test_get_on_a_register_without_briefs_is_none(tmp_path):
    p = str(tmp_path / "empty.db")
    sqlite3.connect(p).close()
    assert briefs.get("dana reyes", p) is None
    assert briefs.seen("dana reyes", p) is None


# --- fingerprint ---

def test_a_priority_change_rewrites_the_brief(db):
    oid = _row("Dana Reyes", "send deck", "pocket:r1#a")
    briefs.refresh(NOW, db, people=PEOPLE, ics="")
    con = sqlite3.connect(db)
    with con:
        con.execute("INSERT OR IGNORE INTO stakes (obligation_id, updated_at) VALUES (?, ?)", (oid, NOW))
        con.execute("UPDATE stakes SET priority=5 WHERE obligation_id=?", (oid,))
    con.close()
    assert briefs.refresh(NOW, db, people=PEOPLE, ics="")["written"] == 1


# --- review round 1, Claude reviewer ---

def test_symmetric_variant_proposals_never_flip_rows_each_sweep(db):
    a = _row("Kit Lomax", "send the quote", "pocket:r1#a")
    b = _row("Kitson Lomax", "book the call", "pocket:r2#a")
    prop = {"keys": {"medium": [
        {"alias_key": "kit lomax", "person_key": "kitson lomax", "display": "Kitson Lomax", "rule": "variant"},
        {"alias_key": "kitson lomax", "person_key": "kit lomax", "display": "Kit Lomax", "rule": "variant"}]},
        "rows": {}}
    persons.apply(prop, ("medium",), path=db, now=NOW, take_backup=False)
    keys = {k for (k,) in _q(db, "SELECT person_key FROM obligations WHERE id IN (?,?)", a, b)}
    assert len(keys) == 1
    n = _q(db, "SELECT COUNT(*) FROM person_resolution")[0][0]
    assert persons.reapply_aliases(db, now=NOW + 60) == 0
    assert _q(db, "SELECT COUNT(*) FROM person_resolution")[0][0] == n
    assert ledger.person_key("Kit Lomax") == keys.pop()


def test_a_merge_does_not_touch_updated_at(db):
    oid = _row("Dana", "old job", "pocket:r1#a")
    ledger.mark_done(oid, db)
    con = sqlite3.connect(db)
    with con:   # finished 90 days ago
        con.execute("UPDATE obligations SET updated_at=? WHERE id=?", (NOW - 90 * 86400, oid))
    con.close()
    before = _q(db, "SELECT updated_at FROM obligations WHERE id=?", oid)
    _apply(db, _key_prop("dana", "dana reyes", "Dana Reyes"))
    assert _q(db, "SELECT updated_at FROM obligations WHERE id=?", oid) == before
    assert persons.undo(oid, db)
    assert _q(db, "SELECT updated_at FROM obligations WHERE id=?", oid) == before


def test_unalias_removes_the_alias_and_puts_its_rows_back(db):
    a = _row("Dana", "send deck", "pocket:r1#a")
    b = _row("Dana", "send the invoice", "pocket:r2#a")
    _apply(db, _key_prop("dana", "dana reyes", "Dana Reyes"))
    assert persons.unalias("Dana", db) == 2
    assert _q(db, "SELECT alias_key FROM person_alias") == []
    assert {k for (k,) in _q(db, "SELECT person_key FROM obligations WHERE id IN (?,?)", a, b)} == {"dana"}
    assert persons.reapply_aliases(db, now=NOW + 60) == 0
    assert ledger.person_key("Dana") == "dana"


def test_a_placed_row_keeps_its_someone_label_through_a_later_merge(db):
    a = _row(ledger.UNKNOWN_PERSON, "intro the insurance agent", "pocket:solo#a")
    _row("Dana", "send deck", "pocket:r1#a")
    persons.apply(persons.propose(db, people=[], speakers={"solo": ["Dana"]}), ("high", "medium"),
                  path=db, now=NOW, take_backup=False)
    assert ledger.get(a)["person"] == "someone Dana mentioned"
    _apply(db, _key_prop("dana", "dana reyes", "Dana Reyes"))
    assert _q(db, "SELECT person, person_key FROM obligations WHERE id=?", a) == [("someone Dana mentioned", "dana reyes")]


def test_an_fyi_mark_rewrites_the_brief(db):
    oid = _row("Dana Reyes", "send deck", "pocket:r1#a")
    _row("Dana Reyes", "book the venue", "pocket:r2#a")
    briefs.refresh(NOW, db, people=PEOPLE, ics="")
    con = sqlite3.connect(db)
    with con:
        con.execute("INSERT OR IGNORE INTO stakes (obligation_id, updated_at) VALUES (?, ?)", (oid, NOW))
        con.execute("UPDATE stakes SET fyi=1 WHERE obligation_id=?", (oid,))
    con.close()
    assert briefs.refresh(NOW, db, people=PEOPLE, ics="")["written"] == 1
