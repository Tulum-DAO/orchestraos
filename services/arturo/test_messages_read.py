"""messages_read: Arturo's read-only view of intake-dev's message store, on SYNTHETIC rows only (never the real store).
The schema below is intake-dev's contract (msg_e95e481d + the digest payload msg_9f655a45): a column they rename or
drop turns test_the_contract_columns red here first."""
import json
import sqlite3
from pathlib import Path

import pytest

from services.arturo import messages_read as mr

DIGEST = json.loads((Path(__file__).parent / "fixtures" / "daily_digest_synthetic.json").read_text())
NOW = 1_795_900_000          # 2026-11-28 ~ Tulum afternoon
LONG = " ".join(f"w{i}" for i in range(40))


def _store(tmp_path, classification=True, digest=True):
    p = tmp_path / "intake-store.db"
    c = sqlite3.connect(p)
    c.execute("CREATE TABLE items (id TEXT PRIMARY KEY, source TEXT NOT NULL, thread TEXT, sender TEXT, from_me INTEGER,"
              " ts INTEGER, text TEXT, url TEXT, meta TEXT, source_id TEXT, summary TEXT, due TEXT, ingested_at INTEGER)")
    rows = [
        ("imessage:1", "imessage", "Dana Fake", "Dana", 0, NOW - 600, "can we move thursday to friday", None, "asks to move Thursday to Friday", "2026-11-29"),
        ("imessage:2", "imessage", "Dana Fake", "Evan Cole", 1, NOW - 300, "sure, friday works", None, None, None),
        ("whatsapp:3", "whatsapp", "Growth JV", "Sam Fake", 0, NOW - 7200, LONG, None, None, None),
        ("whatsapp:4", "whatsapp", "Mom", "Mom", 0, NOW - 100, "dinner sunday?", None, "asks about dinner", None),
        ("whatsapp:5", "whatsapp", "Old Client", "Pat Fake", 0, NOW - 9 * 86400, "invoice question", None, "invoice q", None),
    ]
    c.executemany("INSERT INTO items (id, source, thread, sender, from_me, ts, text, meta, summary, due)"
                  " VALUES (?,?,?,?,?,?,?,?,?,?)", rows)
    if classification:
        c.execute("CREATE TABLE classification (item_id TEXT PRIMARY KEY, klass TEXT, confidence REAL, reason TEXT,"
                  " stage TEXT, classified_at INTEGER)")
        c.executemany("INSERT INTO classification VALUES (?,?,?,?,?,?)", [
            ("imessage:1", "client", 0.9, "roster", "roster", NOW), ("whatsapp:3", "partner", 0.8, "kw", "keyword", NOW),
            ("whatsapp:4", "personal", 0.95, "roster", "roster", NOW)])
    if digest:
        c.execute("CREATE TABLE daily_digest (date TEXT PRIMARY KEY, payload TEXT)")
        c.execute("INSERT INTO daily_digest VALUES (?,?)", (DIGEST["date"], json.dumps(DIGEST)))
    c.commit()
    c.close()
    return p


def test_the_contract_columns(tmp_path):
    p = _store(tmp_path)
    c = sqlite3.connect(p)
    cols = {r[1] for r in c.execute("PRAGMA table_info(items)")}
    assert set(mr.ITEM_COLS) <= cols
    assert {"item_id", "klass"} <= {r[1] for r in c.execute("PRAGMA table_info(classification)")}
    assert {"date", "payload"} <= {r[1] for r in c.execute("PRAGMA table_info(daily_digest)")}
    assert set(DIGEST) >= {"date", "counts", "items"}
    assert set(DIGEST["items"][0]) >= {"thread", "sender", "klass", "summary", "status", "due"}


def test_the_store_is_opened_read_only(tmp_path):
    p = _store(tmp_path)
    with mr._connect(str(p)) as conn:
        with pytest.raises(sqlite3.OperationalError):
            conn.execute("DELETE FROM items")
        with pytest.raises(sqlite3.OperationalError):
            conn.execute("CREATE TABLE x (a)")
    assert len(sqlite3.connect(p).execute("SELECT * FROM items").fetchall()) == 5


def test_a_missing_store_is_unavailable_and_never_created(tmp_path):
    p = tmp_path / "nope.db"
    with pytest.raises(mr.StoreUnavailable):
        mr.search(sender="x", path=str(p))
    assert not p.exists()


def test_search_by_sender_returns_received_messages_with_their_gist(tmp_path):
    p = str(_store(tmp_path))
    rows = mr.search(sender="dana", path=p)
    assert [r["id"] for r in rows] == ["imessage:1"]              # Shaw's own reply is not "what X texted me"
    assert rows[0]["gist"] == "asks to move Thursday to Friday" and rows[0]["klass"] == "client"


def test_a_body_never_leaves_whole(tmp_path):
    p = str(_store(tmp_path))
    g = mr.search(thread="growth", path=p)[0]["gist"]
    assert g.split()[:20] == LONG.split()[:20] and "w20" not in g.split() and g.endswith("...")


def test_thread_reads_both_sides_newest_first(tmp_path):
    p = str(_store(tmp_path))
    rows = mr.thread("dana fake", path=p)
    assert [(r["id"], r["from_me"]) for r in rows] == [("imessage:2", True), ("imessage:1", False)]


def test_recent_leaves_personal_and_old_out(tmp_path):
    p = str(_store(tmp_path))
    ids = [r["id"] for r in mr.recent(24, path=p, now=NOW)]
    assert ids == ["imessage:1", "whatsapp:3"]


def test_recent_works_before_classification_exists(tmp_path):
    p = str(_store(tmp_path, classification=False))
    assert {r["id"] for r in mr.recent(24, path=p, now=NOW)} == {"imessage:1", "whatsapp:3", "whatsapp:4"}


def test_daily_digest_is_intake_devs_payload(tmp_path):
    p = str(_store(tmp_path))
    assert mr.daily_digest(DIGEST["date"], path=p) == DIGEST
    assert mr.daily_digest("2020-01-01", path=p) is None
    (tmp_path / "x").mkdir()
    assert mr.daily_digest(DIGEST["date"], path=str(_store(tmp_path / "x", digest=False))) is None   # no table yet


def test_resolve_date_in_shaws_zone():
    assert mr.resolve_date("today", now=NOW) == "2026-11-28"
    assert mr.resolve_date("yesterday", now=NOW) == "2026-11-27"
    assert mr.resolve_date(None, now=NOW) == "2026-11-28"
    assert mr.resolve_date("2026-11-20") == "2026-11-20"


def test_spoken_answers_are_names_and_gists(tmp_path):
    p = str(_store(tmp_path))
    said = mr.say_rows(mr.search(sender="dana", path=p), "nothing")
    assert "Dana" in said and "asks to move Thursday to Friday" in said and "can we move" not in said
    d = mr.say_digest(DIGEST, DIGEST["date"])
    assert d.startswith(f"Daily update for {DIGEST['date']}: 5 work items, 2 done, 1 waiting.")
    assert "Dana" in d and "waiting" in d
    assert mr.say_digest(None, "2026-11-28") == "No daily update has been prepared for 2026-11-28 yet."


def test_a_busy_day_is_spoken_short_work_only(tmp_path):
    """A real day carried 188 items (120 personal, some automated): the update names work items only, at most
    DIGEST_SAY_MAX of them, and says how many more there are (11-30: a 69-line answer is not a voice answer)."""
    items = ([{"id": f"im:{i}", "sender": f"Client {i}", "klass": "client", "summary": f"ask {i}", "status": "waiting"}
              for i in range(30)]
             + [{"id": f"im:p{i}", "sender": f"Friend {i}", "klass": "personal", "summary": "dinner", "status": "waiting"}
                for i in range(5)]
             + [{"id": f"im:a{i}", "sender": "Bank", "klass": "automated", "summary": "code 1234", "status": "waiting"}
                for i in range(5)])
    payload = {"date": "2026-11-22", "counts": {"work_items": 30, "done": 0, "waiting": 30}, "items": items}
    said = mr.say_digest(payload, "2026-11-22")
    lines = said.splitlines()
    assert len([l for l in lines if l.startswith("- ")]) == mr.DIGEST_SAY_MAX
    assert lines[-1] == f"...and {30 - mr.DIGEST_SAY_MAX} more work items."
    assert "Friend" not in said and "Bank" not in said and "code 1234" not in said


# ---- the Arturo tools on top (arturo-proxy) ----------------------------------------------------------------------
from services.arturo.test_text_turn_brain import P  # noqa: E402,F401 — the shared proxy fixture (ARTURO_STATE in tmp)


def test_the_tools_answer_the_fleet_and_shaws_devices_only(P, tmp_path, monkeypatch):
    monkeypatch.setenv(mr.STORE_ENV, str(_store(tmp_path)))
    for who in ("fleet", "owner:dev1"):
        out = P._as_turn({"principal": who}, P.execute_tool, "messages_search", {"sender": "dana"})
        assert "asks to move Thursday to Friday" in out and "can we move" not in out, (who, out)
    for who in ("device:x", ""):
        out = P._as_turn({"principal": who}, P.execute_tool, "messages_search", {"sender": "dana"})
        assert "Thursday" not in out, (who, out)
    assert "messages_search" not in P._NON_FLEET_ALLOWED and "daily_update" not in P._NON_FLEET_ALLOWED


def test_the_daily_update_tool_reads_intake_devs_digest(P, tmp_path, monkeypatch):
    monkeypatch.setenv(mr.STORE_ENV, str(_store(tmp_path)))
    out = P._as_turn({"principal": "fleet"}, P.execute_tool, "daily_update", {"date": DIGEST["date"]})
    assert out.startswith(f"Daily update for {DIGEST['date']}")
    out = P._as_turn({"principal": "fleet"}, P.execute_tool, "daily_update", {"date": "not a date"})
    assert "today, yesterday" in out


def test_a_missing_store_is_said_plainly(P, tmp_path, monkeypatch):
    monkeypatch.setenv(mr.STORE_ENV, str(tmp_path / "gone.db"))
    out = P._as_turn({"principal": "fleet"}, P.execute_tool, "messages_recent", {})
    assert out == "The message store isn't reachable right now."


def test_like_wildcards_in_a_name_are_literal(tmp_path):
    p = str(_store(tmp_path))
    assert mr.search(sender="_", path=p) == [] and mr.search(sender="%", path=p) == []
    assert mr.thread("_", path=p) == []


def test_a_messages_result_fences_the_rest_of_a_text_turn(P, tmp_path, monkeypatch):
    # other people's words came back: actions wait for Shaw's next words, as on a voice call
    monkeypatch.setenv(mr.STORE_ENV, str(_store(tmp_path)))
    turn = {"principal": "fleet"}
    P._as_turn(turn, P.execute_tool, "messages_recent", {})
    assert turn.get("fenced") is True and P._is_fleet(turn) is False
