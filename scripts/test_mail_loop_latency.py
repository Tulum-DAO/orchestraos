"""mail_loop_latency: ring / read / reply per direction, from a synthetic messages table and ring log."""
import json
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import mail_loop_latency as mll  # noqa: E402


def _db(tmp_path, rows):
    p = tmp_path / "tasks.db"
    con = sqlite3.connect(p)
    con.execute("CREATE TABLE messages (id TEXT, from_agent TEXT, to_agent TEXT, parent_id TEXT, created_at TEXT, "
                "acknowledged_at TEXT)")
    con.executemany("INSERT INTO messages VALUES (?,?,?,?,?,?)", rows)
    con.commit()
    con.close()
    return p


T = "2026-12-12T10:00:{:02d}+00:00"
T_MIN = "2026-12-12T10:{:02d}:00+00:00"


def test_read_reply_and_ring_per_direction(tmp_path):
    db = _db(tmp_path, [
        ("m1", "seat-a", "seat-b", None, T.format(0), T.format(5)),        # read 5 s
        ("m2", "seat-b", "seat-a", "m1", T.format(30), T.format(31)),      # reply to m1 via parent_id: 30 s
        ("m3", "seat-a", "seat-b", None, T_MIN.format(5), None),           # never read
        ("m4", "seat-b", "seat-a", None, T_MIN.format(7), None),           # fresh-send answer to m3: 120 s
        ("x1", "seat-a", "other", None, T.format(1), T.format(2)),         # outside the set: ignored
    ])
    rings = tmp_path / "rings.jsonl"
    rings.write_text(json.dumps({"ts": T.format(2), "agent": "seat-b", "ids": ["m1"]}) + "\n"
                     + "not json\n"
                     + json.dumps({"ts": T.format(9), "agent": "seat-b", "ids": ["m1"]}) + "\n")
    res = mll.measure(db, ["seat-a", "seat-b"], ring_log=str(rings))
    ab = res["seat-a -> seat-b"]
    assert ab["messages"] == 2
    assert ab["ring"] == {"count": 1, "p50_s": 2.0, "p95_s": 2.0}, "first ring wins"
    assert ab["read"]["count"] == 1 and ab["read"]["p50_s"] == 5.0
    assert ab["reply"]["count"] == 2 and sorted([ab["reply"]["p50_s"], ab["reply"]["p95_s"]]) == [30.0, 120.0]
    assert "seat-a -> other" not in res


def test_reply_by_parent_beats_a_later_fresh_send_and_window_applies(tmp_path):
    db = _db(tmp_path, [
        ("m1", "seat-a", "seat-b", None, "2026-12-12T10:00:00+00:00", None),
        ("m2", "seat-b", "seat-a", None, "2026-12-12T10:00:10+00:00", None),   # unrelated chatter
        ("m3", "seat-b", "seat-a", "m1", "2026-12-12T10:01:00+00:00", None),   # the real answer
        ("m4", "seat-a", "seat-b", None, "2026-12-12T11:00:00+00:00", None),
        ("m5", "seat-b", "seat-a", None, "2026-12-14T11:00:00+00:00", None),   # 48 h later: outside a 24 h window
    ])
    res = mll.measure(db, ["seat-a", "seat-b"])
    assert res["seat-a -> seat-b"]["reply"] == {"count": 1, "p50_s": 60.0, "p95_s": 60.0}


def test_a_threaded_follow_up_or_third_seat_is_never_bs_answer(tmp_path):
    db = _db(tmp_path, [
        ("m1", "seat-a", "seat-b", None, "2026-12-12T10:00:00+00:00", None),
        ("m2", "seat-a", "seat-b", "m1", "2026-12-12T10:00:05+00:00", None),   # A's own follow-up in the thread
        ("c1", "seat-c", "seat-a", "m1", "2026-12-12T10:00:06+00:00", None),   # a third seat chimes in
        ("r1", "seat-b", "seat-a", None, "2026-12-12T10:00:10+00:00", None),   # unrelated fresh send from B
        ("r2", "seat-b", "seat-a", "m1", "2026-12-12T10:00:40+00:00", None),   # B's real answer to m1
    ])
    res = mll.measure(db, ["seat-a", "seat-b", "seat-c"])
    # m1 -> r2 (40 s, by thread); m2 has no thread answer -> next fresh send from B after it = r1 (5 s)
    assert sorted([res["seat-a -> seat-b"]["reply"]["p50_s"], res["seat-a -> seat-b"]["reply"]["p95_s"]]) == [5.0, 40.0]


def test_a_threaded_answer_to_another_message_is_not_a_fallback_reply(tmp_path):
    db = _db(tmp_path, [
        ("m1", "seat-a", "seat-b", None, "2026-12-12T10:00:00+00:00", None),   # B never answers this one
        ("m2", "seat-a", "seat-b", None, "2026-12-12T10:00:05+00:00", None),
        ("r", "seat-b", "seat-a", "m2", "2026-12-12T10:00:20+00:00", None),    # answers m2 only
    ])
    res = mll.measure(db, ["seat-a", "seat-b"])
    assert res["seat-a -> seat-b"]["reply"] == {"count": 1, "p50_s": 15.0, "p95_s": 15.0}


def test_ring_log_line_that_is_not_an_object_is_skipped(tmp_path):
    rings = tmp_path / "r.jsonl"
    rings.write_text("[]\n1\n" + json.dumps({"ts": T.format(3), "agent": "seat-b", "ids": ["m1"]}) + "\n")
    assert list(mll.load_rings(str(rings)).keys()) == [("seat-b", "m1")]


def test_pct_nearest_rank():
    assert mll.pct([], 50) is None
    assert mll.pct([3.0], 95) == 3.0
    xs = [float(i) for i in range(1, 101)]
    assert mll.pct(xs, 50) == 50.0
    assert mll.pct(xs, 95) == 95.0


def test_cli_text_and_json(tmp_path, capsys):
    db = _db(tmp_path, [("m1", "seat-a", "seat-b", None, T.format(0), T.format(4))])
    assert mll.main(["--seats", "seat-a,seat-b", "--db", str(db)]) == 0
    assert "seat-a -> seat-b" in capsys.readouterr().out
    assert mll.main(["--seats", "seat-a,seat-b", "--db", str(db), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["seat-a -> seat-b"]["read"]["p50_s"] == 4.0
