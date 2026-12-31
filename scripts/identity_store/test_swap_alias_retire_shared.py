"""execute_swap (the SHARED swap primitive both _db_promote_swap AND the BG make_swap_fn
call) must retire the leftover successor-alias canonical row DB-first, IN the swap txn — so
NEITHER path can leak it (gm msg_6eda7033). The BG/autonomous fire path previously left
`<root>-g<green_gen>` status=online (sid None, no pane) after the swap — the phantom-canonical
accumulation class, recurring on every autonomous fire.

RED test: a swap that promotes green gen N leaves ZERO `<root>-g<N>` alias canonical rows."""
import os

from scripts.identity_store import orchestra_db


def _seed_with_alias(dbp):
    orchestra_db.init_db(dbp)
    c = orchestra_db.get_connection(dbp)
    # the live seat (blue gen1 canonical)
    c.execute("INSERT INTO lineages (root,tier,runtime) VALUES ('seat','T2','gemini')")
    blue = c.execute("INSERT INTO generations (root,generation,session_id,model) "
                     "VALUES ('seat',1,'blue','m')").lastrowid
    c.execute("INSERT INTO canonical (root,generation_id,tmux_session,status) "
              "VALUES ('seat',?,'seat','online')", (blue,))
    # the BG spawn registered the successor under its OWN temp lineage `seat-g2`
    # (its own canonical row, generation 1, sid NULL) — the leak shape.
    c.execute("INSERT INTO lineages (root,tier,runtime) VALUES ('seat-g2','T2','gemini')")
    alias_gen = c.execute("INSERT INTO generations (root,generation,session_id,model) "
                          "VALUES ('seat-g2',1,NULL,'m')").lastrowid
    c.execute("INSERT INTO canonical (root,generation_id,tmux_session,status) "
              "VALUES ('seat-g2',?,'seat-g2','online')", (alias_gen,))
    c.commit()
    return c, blue, alias_gen


def test_bg_swap_leaves_zero_alias_canonical_rows(tmp_path):
    dbp = os.path.join(tmp_path, "orchestra-registry.db")
    c, blue, alias_gen = _seed_with_alias(dbp)
    # a BG swap promotes green gen2 under 'seat' (make_swap_fn -> swap_generation ->
    # execute_swap). No aliases_retired list is threaded on this path.
    orchestra_db.execute_swap(
        c, "seat", {"generation": 2, "session_id": "green", "model": "m"},
        blue_generation_id=blue)
    # the deterministic alias canonical row `seat-g2` must be GONE (DB-first retire) ...
    assert c.execute("SELECT 1 FROM canonical WHERE root='seat-g2'").fetchone() is None
    # ... its generation retired (resumable/archived) ...
    assert c.execute("SELECT retired_at FROM generations WHERE id=?", (alias_gen,)
                     ).fetchone()["retired_at"] is not None
    # ... and the lineage row LEFT (retire never drops lineages).
    assert c.execute("SELECT 1 FROM lineages WHERE root='seat-g2'").fetchone() is not None
    # the promoted seat is intact.
    row = c.execute("SELECT g.generation FROM canonical c JOIN generations g "
                    "ON g.id=c.generation_id WHERE c.root='seat'").fetchone()
    assert row["generation"] == 2
    c.close()


def test_swap_no_alias_row_is_noop(tmp_path):
    """No `<root>-g<N>` alias present -> the swap still works, nothing spurious retired."""
    dbp = os.path.join(tmp_path, "orchestra-registry.db")
    orchestra_db.init_db(dbp)
    c = orchestra_db.get_connection(dbp)
    c.execute("INSERT INTO lineages (root,tier,runtime) VALUES ('seat','T2','claude')")
    blue = c.execute("INSERT INTO generations (root,generation,session_id,model) "
                     "VALUES ('seat',1,'b','m')").lastrowid
    c.execute("INSERT INTO canonical (root,generation_id,tmux_session,status) "
              "VALUES ('seat',?,'seat','online')", (blue,))
    c.commit()
    orchestra_db.execute_swap(
        c, "seat", {"generation": 2, "session_id": "g", "model": "m"},
        blue_generation_id=blue)
    assert c.execute("SELECT g.generation FROM canonical c JOIN generations g "
                     "ON g.id=c.generation_id WHERE c.root='seat'").fetchone()["generation"] == 2
    c.close()


# --- roster fix (a) (gm msg_3f860a5c): the swap retires the alias's DOCUMENTS too ---------------
# The green's boot wrote agent-sessions.json + registry.json docs under `<root>-g<N>`, status 'online'
# and the promoted seat's own sid. Served verbatim, they read as a second online seat on that sid.

import json  # noqa: E402


def _doc(c, file, kind, key):
    row = c.execute("SELECT payload_json FROM source_records WHERE file=? AND kind=? AND key=?",
                    (file, kind, key)).fetchone()
    return json.loads(row["payload_json"]) if row else None


def _seed_alias_docs(c, alias="seat-g2", sid="green"):
    sess = {"session_id": sid, "name": alias, "tmux_session": alias, "lineage_root": "seat",
            "status": "online"}
    reg = {"name": alias, "lineage_root": alias, "session_id": sid, "status": "online",
           "cwd": "/w", "generation": 1}
    other = {"session_id": "x", "name": "other-g2", "lineage_root": "other", "status": "online"}
    for file, kind, key, rec in (("agent-sessions.json", "session", alias, sess),
                                 ("registry.json", "agent", alias, reg),
                                 ("agent-sessions.json", "session", "other-g2", other),
                                 ("agent-sessions.json", "session", "seat-g3", dict(sess, name="seat-g3", session_id="later-green"))):
        c.execute("INSERT INTO source_records (file, kind, key, ordinal, payload_json) VALUES (?,?,?,0,?)",
                  (file, kind, key, json.dumps(rec)))
    c.commit()
    return sess, reg


def test_swap_retires_the_alias_session_and_registry_docs_in_place(tmp_path):
    dbp = os.path.join(tmp_path, "orchestra-registry.db")
    c, blue, _ = _seed_with_alias(dbp)
    sess, reg = _seed_alias_docs(c)
    orchestra_db.execute_swap(
        c, "seat", {"generation": 2, "session_id": "green", "model": "m"},
        blue_generation_id=blue, now="2026-12-31T12:00:00Z")
    closed = ("status", "retired_at", "resumable", "session_id", "resume_command", "retired_note")
    for file, kind, before in (("agent-sessions.json", "session", sess), ("registry.json", "agent", reg)):
        after = _doc(c, file, kind, "seat-g2")
        assert after["status"] == "retired" and after["retired_at"] == "2026-12-31T12:00:00Z"
        # closed like the sync promote's aliases: exactly one row claims the sid
        assert after["resumable"] is False and after["session_id"] is None and after["resume_command"] is None
        assert "seat" in after["retired_note"]
        # every other field kept: lineage_root still routes mail sent to the alias name
        assert {k: v for k, v in after.items() if k not in closed} == \
            {k: v for k, v in before.items() if k not in closed}
    # only THIS swap's alias: another lineage's alias and a later generation's alias are untouched
    assert _doc(c, "agent-sessions.json", "session", "other-g2")["status"] == "online"
    assert _doc(c, "agent-sessions.json", "session", "seat-g3")["status"] == "online"
    c.close()


def test_alias_docs_retire_even_when_the_canonical_alias_row_is_already_gone(tmp_path):
    """The sync promote path can drop the alias canonical row before execute_swap: its docs still retire."""
    dbp = os.path.join(tmp_path, "orchestra-registry.db")
    c, blue, _ = _seed_with_alias(dbp)
    c.execute("DELETE FROM canonical WHERE root='seat-g2'")
    c.commit()
    _seed_alias_docs(c)
    orchestra_db.execute_swap(
        c, "seat", {"generation": 2, "session_id": "green", "model": "m"},
        blue_generation_id=blue)
    assert _doc(c, "agent-sessions.json", "session", "seat-g2")["status"] == "retired"
    c.close()


def test_a_failed_swap_leaves_the_alias_docs_online(tmp_path):
    dbp = os.path.join(tmp_path, "orchestra-registry.db")
    c, blue, _ = _seed_with_alias(dbp)
    _seed_alias_docs(c)
    try:
        orchestra_db.execute_swap(
            c, "seat", {"generation": 2, "session_id": "green", "model": "m"},
            blue_generation_id=blue, _fail_after=4)
    except RuntimeError:
        pass
    assert _doc(c, "agent-sessions.json", "session", "seat-g2")["status"] == "online"
    c.close()


def test_only_a_doc_carrying_the_greens_sid_is_closed(tmp_path):
    """A real seat that happens to be named <root>-g<N> (its own sid) and a non-object payload are left alone."""
    dbp = os.path.join(tmp_path, "orchestra-registry.db")
    c, blue, _ = _seed_with_alias(dbp)
    real = {"session_id": "real-seat-sid", "name": "seat-g2", "status": "online"}
    c.execute("INSERT INTO source_records (file, kind, key, ordinal, payload_json) VALUES (?,?,?,0,?)",
              ("agent-sessions.json", "session", "seat-g2", json.dumps(real)))
    c.execute("INSERT INTO source_records (file, kind, key, ordinal, payload_json) VALUES (?,?,?,0,?)",
              ("registry.json", "agent", "seat-g2", "[1, 2]"))
    c.commit()
    orchestra_db.execute_swap(
        c, "seat", {"generation": 2, "session_id": "green", "model": "m"},
        blue_generation_id=blue)
    assert _doc(c, "agent-sessions.json", "session", "seat-g2") == real
    assert c.execute("SELECT payload_json FROM source_records WHERE file='registry.json' AND key='seat-g2'"
                     ).fetchone()["payload_json"] == "[1, 2]"
    c.close()


def test_after_the_swap_one_session_doc_claims_the_sid(tmp_path):
    """The sid-counting readers (agent-recovery.sh skips a shared sid) see the promoted seat once."""
    dbp = os.path.join(tmp_path, "orchestra-registry.db")
    c, blue, _ = _seed_with_alias(dbp)
    _seed_alias_docs(c)
    c.execute("INSERT INTO source_records (file, kind, key, ordinal, payload_json) VALUES (?,?,?,0,?)",
              ("agent-sessions.json", "session", "seat",
               json.dumps({"session_id": "green", "status": "online", "resumable": True})))
    c.commit()
    orchestra_db.execute_swap(
        c, "seat", {"generation": 2, "session_id": "green", "model": "m"},
        blue_generation_id=blue)
    claims = [r["key"] for r in c.execute(
        "SELECT key FROM source_records WHERE file='agent-sessions.json' "
        "AND json_extract(payload_json, '$.session_id')='green'")]
    assert claims == ["seat"]
    c.close()


# --- only the green's OWN alias canonical row is dropped (gm msg_51765eeb) ----------------------
# The row must point at a generation of the alias lineage itself, with no sid (the boot slot) or the
# green's sid. Anything else is another seat that happens to carry the name: kept, and logged.

def _alias_row(c):
    return c.execute("SELECT generation_id FROM canonical WHERE root='seat-g2'").fetchone()


def test_a_green_without_a_sid_drops_its_alias_slot_holding_the_live_sid(tmp_path):
    """The BG death cold-spawn: the swap's green dict was built before the spawn, so it has no sid, while the
    spawn already wrote the live sid onto the alias generation (fenced review r1 on #1011)."""
    dbp = os.path.join(tmp_path, "orchestra-registry.db")
    c, blue, alias_gen = _seed_with_alias(dbp)
    c.execute("UPDATE generations SET session_id='live-green' WHERE id=?", (alias_gen,))
    c.commit()
    orchestra_db.execute_swap(
        c, "seat", {"generation": 2, "model": "m"},
        blue_generation_id=blue)
    assert _alias_row(c) is None
    assert c.execute("SELECT retired_at FROM generations WHERE id=?", (alias_gen,)
                     ).fetchone()["retired_at"] is not None
    c.close()


def test_the_greens_sid_on_its_alias_slot_is_cleared_first_then_the_row_dropped(tmp_path):
    dbp = os.path.join(tmp_path, "orchestra-registry.db")
    c, blue, alias_gen = _seed_with_alias(dbp)
    c.execute("UPDATE generations SET session_id='green' WHERE id=?", (alias_gen,))
    c.commit()
    orchestra_db.execute_swap(
        c, "seat", {"generation": 2, "session_id": "green", "model": "m"},
        blue_generation_id=blue)
    assert _alias_row(c) is None
    c.close()


def test_a_real_seat_named_like_the_alias_keeps_its_canonical_row(tmp_path, capsys):
    dbp = os.path.join(tmp_path, "orchestra-registry.db")
    c, blue, alias_gen = _seed_with_alias(dbp)
    c.execute("UPDATE generations SET session_id='someone-else' WHERE id=?", (alias_gen,))
    c.commit()
    orchestra_db.execute_swap(
        c, "seat", {"generation": 2, "session_id": "green", "model": "m"},
        blue_generation_id=blue)
    assert _alias_row(c)["generation_id"] == alias_gen
    assert c.execute("SELECT retired_at FROM generations WHERE id=?", (alias_gen,)
                     ).fetchone()["retired_at"] is None
    assert "kept canonical row 'seat-g2'" in capsys.readouterr().err
    # the swap itself still happened
    assert c.execute("SELECT g.generation FROM canonical c JOIN generations g "
                     "ON g.id=c.generation_id WHERE c.root='seat'").fetchone()["generation"] == 2
    c.close()


def test_an_alias_row_pointing_into_another_lineage_is_kept(tmp_path, capsys):
    dbp = os.path.join(tmp_path, "orchestra-registry.db")
    c, blue, alias_gen = _seed_with_alias(dbp)
    # the alias name's canonical row points at a sid-less generation of ANOTHER lineage, not its own
    c.execute("INSERT INTO lineages (root,tier,runtime) VALUES ('other','T2','gemini')")
    other = c.execute("INSERT INTO generations (root,generation,session_id,model) "
                      "VALUES ('other',1,NULL,'m')").lastrowid
    c.execute("UPDATE canonical SET generation_id=? WHERE root='seat-g2'", (other,))
    c.commit()
    orchestra_db.execute_swap(
        c, "seat", {"generation": 2, "session_id": "green", "model": "m"},
        blue_generation_id=blue)
    assert _alias_row(c)["generation_id"] == other
    assert c.execute("SELECT retired_at FROM generations WHERE id=?", (other,)
                     ).fetchone()["retired_at"] is None
    assert "kept canonical row 'seat-g2'" in capsys.readouterr().err
    c.close()
