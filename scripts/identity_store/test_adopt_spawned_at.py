"""adopt_identity records birth columns on INSERT only.

A new generation gets spawned_at at the moment of the insert and spawned_by from
the identity dict. Adopting a root and generation that already has a row does
not rewrite those columns, including when they are still NULL.
"""
import datetime

from scripts.identity_store import orchestra_db


def _ident(**over):
    base = {
        "root": "seat-a",
        "generation": 1,
        "model": "m",
        "tier": "T1",
        "runtime": "grok",
        "spawned_by": "spawn",
    }
    base.update(over)
    return base


def _open(tmp_path):
    path = tmp_path / "orchestra-registry.db"
    orchestra_db.init_db(str(path))
    return orchestra_db.get_connection(str(path))


def _birth(conn, root="seat-a"):
    return conn.execute(
        "SELECT spawned_at, spawned_by FROM generations WHERE root=?",
        (root,)).fetchone()


def test_new_identity_gets_spawned_at_within_one_second(tmp_path):
    conn = _open(tmp_path)
    try:
        before = datetime.datetime.now(datetime.timezone.utc)
        orchestra_db.adopt_identity(conn, _ident())
        after = datetime.datetime.now(datetime.timezone.utc)
        row = _birth(conn)
        assert row["spawned_by"] == "spawn"
        stamped = datetime.datetime.fromisoformat(row["spawned_at"])
        assert stamped.tzinfo is not None
        assert before - datetime.timedelta(seconds=1) <= stamped <= after + datetime.timedelta(seconds=1)
    finally:
        conn.close()


def test_new_identity_without_spawned_by_stores_null(tmp_path):
    conn = _open(tmp_path)
    try:
        ident = _ident()
        del ident["spawned_by"]
        orchestra_db.adopt_identity(conn, ident)
        row = _birth(conn)
        assert row["spawned_at"] is not None
        assert row["spawned_by"] is None
    finally:
        conn.close()


def test_readopt_leaves_existing_spawned_at_unchanged(tmp_path):
    conn = _open(tmp_path)
    try:
        conn.execute(
            "INSERT INTO lineages (root, tier, runtime) VALUES ('seat-a', 'T1', 'grok')")
        conn.execute(
            "INSERT INTO generations (root, generation, model, spawned_at, spawned_by) "
            "VALUES ('seat-a', 1, 'm', '1999-01-01T00:00:00+00:00', 'original')")
        orchestra_db.adopt_identity(conn, _ident(spawned_by="later"))
        row = _birth(conn)
        assert row["spawned_at"] == "1999-01-01T00:00:00+00:00"
        assert row["spawned_by"] == "original"
    finally:
        conn.close()


def test_readopt_of_a_null_birth_row_stays_null(tmp_path):
    conn = _open(tmp_path)
    try:
        conn.execute(
            "INSERT INTO lineages (root, tier, runtime) VALUES ('seat-a', 'T1', 'grok')")
        conn.execute(
            "INSERT INTO generations (root, generation, model) VALUES ('seat-a', 1, 'm')")
        orchestra_db.adopt_identity(conn, _ident(spawned_by="later"))
        row = _birth(conn)
        assert row["spawned_at"] is None
        assert row["spawned_by"] is None
    finally:
        conn.close()
