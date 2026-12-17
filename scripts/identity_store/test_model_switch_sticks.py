"""A stored-model write reaches every row that can become canonical next (gm msg_0900e7c2, 12-17).

intentmagic-health-page: Shaw's switch to Opus 5.5 was lost at rotation. Two holes, both measured:
  (a) a switch on the GREEN pane is stored through its alias '<root>-g<N>', a pseudo-lineage of its own; the
      real (root, N) slot that becomes canonical at promote kept the old model;
  (b) a switch on the BLUE wrote only the canonical row; a green prewarmed before it kept the old model and
      brought it back at promote.
"""
import os

import pytest

from scripts.identity_store import orchestra_db, shims

ROOT = "seat"
OLD, NEW = "claude-opus-4-8[1m]", "claude-opus-5-5[1m]"


@pytest.fixture
def c(tmp_path):
    dbp = os.path.join(tmp_path, "orchestra-registry.db")
    orchestra_db.init_db(dbp)
    conn = orchestra_db.get_connection(dbp)
    yield conn
    conn.close()


def _gen(c, root, n, model=OLD, sid=None, promoted=None, retired=None):
    return c.execute("INSERT INTO generations (root,generation,session_id,model,promoted_at,retired_at) "
                     "VALUES (?,?,?,?,?,?)", (root, n, sid, model, promoted, retired)).lastrowid


def _seed(c, green=True):
    """seat: gen 1 retired, gen 2 canonical (blue), gen 3 a prewarmed green slot + its 'seat-g3' alias row."""
    c.execute("INSERT INTO lineages (root,tier,runtime) VALUES (?,?,?)", (ROOT, "T1", "claude"))
    _gen(c, ROOT, 1, sid="s1", promoted="t0", retired="t1")
    blue = _gen(c, ROOT, 2, sid="s2", promoted="t1")
    c.execute("INSERT INTO canonical (root,generation_id,tmux_session,status) VALUES (?,?,?,?)",
              (ROOT, blue, ROOT, "online"))
    ids = {"blue": blue}
    if green:
        ids["slot"] = _gen(c, ROOT, 3)
        c.execute("INSERT INTO lineages (root,tier,runtime) VALUES (?,?,?)", (f"{ROOT}-g3", "T1", "claude"))
        ids["alias"] = _gen(c, f"{ROOT}-g3", 1, sid="s3")
        c.execute("INSERT INTO canonical (root,generation_id,tmux_session,status) VALUES (?,?,?,?)",
                  (f"{ROOT}-g3", ids["alias"], f"{ROOT}-g3", "online"))
    c.commit()
    return ids


def _model(c, gid):
    return c.execute("SELECT model FROM generations WHERE id=?", (gid,)).fetchone()["model"]


def test_blue_switch_reaches_the_prewarmed_green_slot_and_its_alias(c):
    ids = _seed(c)
    shims.sessions_update(c, ROOT, {"model": NEW})
    assert [_model(c, ids[k]) for k in ("blue", "slot", "alias")] == [NEW, NEW, NEW]


def test_green_alias_switch_reaches_the_real_slot(c):
    ids = _seed(c)
    shims.sessions_update(c, f"{ROOT}-g3", {"model": NEW})
    assert _model(c, ids["alias"]) == NEW
    assert _model(c, ids["slot"]) == NEW        # the row that becomes canonical at promote
    assert _model(c, ids["blue"]) == OLD        # the blue pane was not switched: its row is not touched


def test_retired_and_older_rows_are_never_touched(c):
    ids = _seed(c)
    old = c.execute("SELECT id FROM generations WHERE root=? AND generation=1", (ROOT,)).fetchone()["id"]
    shims.sessions_update(c, ROOT, {"model": NEW})
    assert _model(c, old) == OLD


def test_alias_of_a_promoted_generation_never_rewrites_the_canonical(c):
    """After a promote the old alias pseudo-row lingers ('seat-g2' -> gen 2, now canonical). A write through
    it must not reach the canonical row: that pane is gone, the seat runs under the bare root."""
    ids = _seed(c, green=False)
    c.execute("INSERT INTO lineages (root,tier,runtime) VALUES (?,?,?)", (f"{ROOT}-g2", "T1", "claude"))
    a2 = _gen(c, f"{ROOT}-g2", 1, sid="s2a")
    c.execute("INSERT INTO canonical (root,generation_id,tmux_session,status) VALUES (?,?,?,?)",
              (f"{ROOT}-g2", a2, f"{ROOT}-g2", "online"))
    c.commit()
    shims.sessions_update(c, f"{ROOT}-g2", {"model": NEW})
    assert _model(c, ids["blue"]) == OLD


def test_a_non_model_write_touches_no_peer(c):
    ids = _seed(c)
    shims.sessions_update(c, ROOT, {"note": "x"})
    assert [_model(c, ids[k]) for k in ("blue", "slot", "alias")] == [OLD, OLD, OLD]


def test_no_green_is_the_old_single_row_write(c):
    ids = _seed(c, green=False)
    out = shims.sessions_update(c, ROOT, {"model": NEW})
    assert _model(c, ids["blue"]) == NEW and out["updated"] == ["model"]


@pytest.mark.parametrize("where", ["blue", "green"])
def test_switch_then_promote_puts_the_new_head_on_the_switched_model(c, where):
    """The defect end to end: switch (blue or green) -> promote the prewarmed green -> the new canonical
    head is on the switched model, so its next spawn passes it."""
    ids = _seed(c)
    shims.sessions_update(c, ROOT if where == "blue" else f"{ROOT}-g3", {"model": NEW})
    orchestra_db.execute_swap(c, ROOT, {"generation": 3, "session_id": "s3", "model": OLD}, ids["blue"])
    head = c.execute("SELECT g.id, g.model FROM canonical k JOIN generations g ON g.id=k.generation_id "
                     "WHERE k.root=?", (ROOT,)).fetchone()
    assert head["id"] == ids["slot"] and head["model"] == NEW


# --- a person's own /model, seen in the transcript (model_reconcile) ---------------------------------------------
import json  # noqa: E402

from scripts.identity_store import model_reconcile as MR  # noqa: E402


def _line(kind, **kw):
    if kind == "set":
        return {"type": "user", "timestamp": kw.get("ts", "2026-12-17T03:00:00Z"), "message": {"role": "user", "content":
                f"<local-command-stdout>Set model to {kw['display']}</local-command-stdout>"}}
    if kind == "answer":
        return {"type": "assistant", "message": {"model": kw["model"], "content": []}}
    return {"type": "user", "message": {"role": "user", "content": [
        {"type": "tool_result", "content": f"<local-command-stdout>Set model to {kw['display']}</local-command-stdout>"}]}}


def _transcript(tmp_path, *rows):
    p = tmp_path / "t.jsonl"
    p.write_text("".join(json.dumps(r) + "\n" for r in rows))
    return p


@pytest.mark.parametrize("display,answered,want", [
    ("\x1b[1mclaude-opus-5-5[1m]\x1b[22m", "claude-opus-5-5", NEW),
    ("claude-opus-5-5[1m]", "claude-opus-5-5", NEW),
    ("Opus 5.5 (1M context)", "claude-opus-5-5", NEW),
    ("Opus 5.5", "claude-opus-5-5", "claude-opus-5-5"),
    ("Opus 5", "claude-opus-5-5", None),               # 5 is not 5.5
])
def test_an_answered_set_model_line_names_the_id(tmp_path, display, answered, want):
    p = _transcript(tmp_path, _line("answer", model="claude-opus-4-8"), _line("set", display=display),
                    _line("answer", model=answered))
    got = MR.explicit_switch(p)
    assert (got[0] if got else None) == want


def test_a_switch_not_yet_answered_on_is_not_taken(tmp_path):
    p = _transcript(tmp_path, _line("answer", model="claude-opus-4-8"), _line("set", display=NEW))
    assert MR.explicit_switch(p) is None


def test_no_switch_line_is_nothing_even_when_the_answers_differ(tmp_path):
    """A model the CLI fell back to on its own is not a person's pick."""
    p = _transcript(tmp_path, _line("answer", model="claude-opus-5-5"))
    assert MR.explicit_switch(p) is None


def test_a_set_line_quoted_in_a_tool_result_is_not_a_switch(tmp_path):
    p = _transcript(tmp_path, _line("tool", display=NEW), _line("answer", model="claude-opus-5-5"))
    assert MR.explicit_switch(p) is None


def test_only_the_newest_switch_counts(tmp_path):
    p = _transcript(tmp_path, _line("set", display=NEW), _line("answer", model="claude-opus-5-5"),
                    _line("set", display=OLD), _line("answer", model="claude-opus-4-8"))
    assert MR.explicit_switch(p)[0] == OLD


def _reconcile_seed(tmp_path, monkeypatch, transcript):
    od = tmp_path / "od"
    (od / "state").mkdir(parents=True)
    dbp = str(od / "state" / "orchestra-registry.db")
    orchestra_db.init_db(dbp)
    conn = orchestra_db.get_connection(dbp)
    ids = _seed(conn)
    conn.close()
    monkeypatch.setattr(MR, "_switch_in_transcript", lambda sid: MR.explicit_switch(transcript) if sid == "s2" else None)
    monkeypatch.setenv("AGENT_MODEL_PENDING_FILE", str(tmp_path / "pending.json"))
    writes = []
    monkeypatch.setattr(MR.identity_writer, "update_session", lambda d, root, f: writes.append((root, f)) or True)
    monkeypatch.setattr(MR.identity_writer, "project_now", lambda d: True)
    return str(od), ids, writes


def test_reconcile_stores_a_persons_own_switch_on_the_seat(tmp_path, monkeypatch):
    t = _transcript(tmp_path, _line("set", display=NEW), _line("answer", model="claude-opus-5-5"))
    od, _, writes = _reconcile_seed(tmp_path, monkeypatch, t)
    dry = MR.reconcile(od)
    assert [(x["root"], x["model"]) for x in dry["switched"]] == [(ROOT, NEW)] and writes == []
    MR.reconcile(od, apply=True)
    assert writes == [(ROOT, {"model": NEW})]


def test_reconcile_leaves_a_seat_already_on_its_stored_model(tmp_path, monkeypatch):
    t = _transcript(tmp_path, _line("set", display=OLD), _line("answer", model="claude-opus-4-8"))
    od, _, writes = _reconcile_seed(tmp_path, monkeypatch, t)
    assert MR.reconcile(od, apply=True)["switched"] == [] and writes == []


def test_a_dated_answer_matches_its_typed_id(tmp_path):
    p = _transcript(tmp_path, _line("set", display="claude-sonnet-5-5"),
                    _line("answer", model="claude-sonnet-5-5-20261101"))
    assert MR.explicit_switch(p)[0] == "claude-sonnet-5-5"


@pytest.mark.parametrize("stored,switch,gw_at,want", [
    (OLD, (NEW, "2026-12-17T03:00:00Z"), None, NEW),
    ("claude-opus-5-5", (NEW, "2026-12-17T03:00:00Z"), None, NEW),          # 200k -> 1M: taken (full id)
    (NEW, ("claude-opus-5-5", "2026-12-17T03:00:00Z"), None, None),          # 1M -> 200k: never for a seat
    (NEW, (NEW, "2026-12-17T03:00:00Z"), None, None),
    (OLD, (NEW, "2026-12-17T03:00:00Z"), "2026-12-17T03:05:00+00:00", None),  # the gateway switched later
    (OLD, (NEW, "2026-12-17T03:10:00Z"), "2026-12-17T03:05:00+00:00", NEW),
    (OLD, (NEW, None), "2026-12-17T03:05:00+00:00", None),                   # undated vs a gateway record
])
def test_adopt(stored, switch, gw_at, want):
    assert MR.adopt(stored, switch, gw_at) == want


def test_reconcile_skips_a_set_line_older_than_the_gateways_last_switch(tmp_path, monkeypatch):
    t = _transcript(tmp_path, _line("set", display=NEW, ts="2026-12-17T03:00:00Z"), _line("answer", model="claude-opus-5-5"))
    od, _, writes = _reconcile_seed(tmp_path, monkeypatch, t)
    (tmp_path / "pending.json").write_text(json.dumps({"pending": {}, "last": {
        ROOT: {"model": OLD, "at": "2026-12-17T03:30:00+00:00", "outcome": "switched"}}}))
    assert MR.reconcile(od, apply=True)["switched"] == [] and writes == []


# --- review on #946: orphan slots, look-alike lineages, the real lookup -------------------------------------------
def test_an_orphan_older_green_slot_is_never_rewritten(c):
    ids = _seed(c)
    newer = _gen(c, ROOT, 4)
    c.commit()
    shims.sessions_update(c, ROOT, {"model": NEW})
    assert _model(c, newer) == NEW and _model(c, ids["slot"]) == OLD


def test_a_rotated_lineage_named_like_an_alias_is_a_seat(c):
    """'seat-g3' that rotated on its own (gen 2 canonical) is written like any seat, never mapped to 'seat'."""
    ids = _seed(c)
    c.execute("UPDATE generations SET promoted_at='t5' WHERE id=?", (ids["alias"],))
    g2 = _gen(c, f"{ROOT}-g3", 2, sid="s3b", promoted="t6")
    c.execute("UPDATE canonical SET generation_id=? WHERE root=?", (g2, f"{ROOT}-g3"))
    c.commit()
    shims.sessions_update(c, f"{ROOT}-g3", {"model": NEW})
    assert _model(c, g2) == NEW and _model(c, ids["slot"]) == OLD


def test_green_alias_sessions_reads_the_newest_live_slot(tmp_path, monkeypatch):
    from scripts.identity_store import identity_writer
    monkeypatch.setenv("IDENTITY_STORE_CUTOVER", "1")
    (tmp_path / "state").mkdir()
    dbp = os.path.join(tmp_path, "state", "orchestra-registry.db")
    orchestra_db.init_db(dbp)
    conn = orchestra_db.get_connection(dbp)
    _seed(conn)
    conn.close()
    assert identity_writer.green_alias_sessions(str(tmp_path), ROOT) == [f"{ROOT}-g3"]
    assert identity_writer.green_alias_sessions(str(tmp_path), f"{ROOT}-g3") == []
    assert identity_writer.green_alias_sessions(str(tmp_path), "nope") == []



def test_reconcile_never_adopts_from_a_green_alias(tmp_path, monkeypatch):
    """grok-gm on #946: blue switched to NEW (slot NEW), the green pane still answers OLD while its pick waits.
    Adopting its old Set line through the alias would put OLD back on the slot the promote takes."""
    od = tmp_path / "od"
    (od / "state").mkdir(parents=True)
    dbp = str(od / "state" / "orchestra-registry.db")
    orchestra_db.init_db(dbp)
    conn = orchestra_db.get_connection(dbp)
    ids = _seed(conn)
    shims.sessions_update(conn, ROOT, {"model": NEW})
    conn.close()
    t = _transcript(tmp_path, _line("set", display=OLD), _line("answer", model="claude-opus-4-8"))
    monkeypatch.setattr(MR, "_switch_in_transcript", lambda sid: MR.explicit_switch(t) if sid == "s3" else None)
    monkeypatch.setenv("AGENT_MODEL_PENDING_FILE", str(tmp_path / "pending.json"))
    monkeypatch.setenv("IDENTITY_STORE_CUTOVER", "1")             # the real writer, through model_peers
    monkeypatch.setattr(MR.identity_writer, "project_now", lambda d: True)
    MR.reconcile(str(od), apply=True)
    c2 = orchestra_db.get_connection(dbp)
    try:
        assert _model(c2, ids["slot"]) == NEW and _model(c2, ids["alias"]) == NEW
    finally:
        c2.close()


def test_reconcile_waits_while_a_switch_is_pending_for_the_seat(tmp_path, monkeypatch):
    t = _transcript(tmp_path, _line("set", display=NEW), _line("answer", model="claude-opus-5-5"))
    od, _, writes = _reconcile_seed(tmp_path, monkeypatch, t)
    (tmp_path / "pending.json").write_text(json.dumps({"pending": {ROOT: {"model": OLD}}, "last": {}}))
    assert MR.reconcile(od, apply=True)["switched"] == [] and writes == []
