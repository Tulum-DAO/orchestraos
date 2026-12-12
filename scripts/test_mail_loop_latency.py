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
