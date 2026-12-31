"""card_reply_tripwire: counts operator-opened turns whose reply talks about a card with no full id (or a short id),
using the guard's own detection; mail, quiet and full-id replies are not misses; old turns are out of the window."""
import importlib.util
import json
import os
import time

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("card_reply_tripwire", os.path.join(HERE, "card_reply_tripwire.py"))
T = importlib.util.module_from_spec(spec)
spec.loader.exec_module(T)

NOW = time.time()


def _iso(age_s):
    return time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(NOW - age_s))


def _write(tmp_path, turns, name="s1.jsonl"):
    d = tmp_path / "projects" / "-home-x-repo"
    d.mkdir(parents=True, exist_ok=True)
    rows = []
    for opener, reply, age in turns:
        rows.append({"type": "user", "timestamp": _iso(age), "message": {"role": "user", "content": opener}})
        rows.append({"type": "assistant", "timestamp": _iso(age - 1),
                     "message": {"role": "assistant", "content": [{"type": "text", "text": reply}]}})
    (d / name).write_text("\n".join(json.dumps(r) for r in rows) + "\n")
    return str(tmp_path / "projects")


def test_misses_are_operator_turns_about_a_card_with_no_full_id(tmp_path):
    projects = _write(tmp_path, [
        ("is it waiting?", "Your card is still waiting on your phone.", 600),             # miss
        ("and the bill?", "Its one decision is card apr_9e9e9e9e: the bill.", 500),       # miss (short id)
        ("ok?", "Your card apr_1a2b3c4d_11112222 is waiting.", 400),                     # full id: fine
        ("[MSG from gm | high] x", "Your card is still waiting.", 300),                  # mail turn
        ("status", "Your card is still waiting.\n\n⤷ quiet", 200),                       # quiet turn
        ("You are an independent code reviewer. Read-only.", "Your card is still waiting.", 150),   # headless brief
        ("old one", "Your card is still waiting.", 3 * 86400),                           # out of the window
    ])
    found = T.misses(projects, 24, now=NOW)
    assert [f["what"][:9] for f in found] == ["Your card", "short id "]
    assert "apr_9e9e9e9e" in found[1]["what"]
    text = T.report(found, 24)
    assert text.startswith("card reply tripwire: 2 miss(es)")


def test_no_miss_reports_zero(tmp_path):
    projects = _write(tmp_path, [("hi", "Tests pass.", 60)])
    assert T.misses(projects, 24, now=NOW) == []
    assert "0 miss(es)" in T.report([], 24)
