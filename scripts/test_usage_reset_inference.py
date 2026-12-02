"""Reset inference + age on usage rows (gm msg_b94397e4, Shaw 12-01): a login whose token expired kept showing
weekly 100% nine hours after that week reset. A window whose reset has passed reads 0% (inferred, still greyed),
and every row says how old its reading is and why the last poll failed."""
import json

import scripts.usage_meter as U

NOW = 1796160000


def _snap(tmp_path, account, windows, as_of, status=None):
    d = U.claude_usage_dir(tmp_path)
    d.mkdir(parents=True, exist_ok=True)
    (d / f"api-claude-{account}.json").write_text(json.dumps(
        {"schema": 1, "provider": "claude", "account": account, "windows": windows, "as_of": as_of,
         "source": "claude-api", "keyed_by": "account"}))
    if status is not None:
        p = d / "poll-state.json"
        st = json.loads(p.read_text()) if p.exists() else {}
        st[f"claude:{account}"] = {"last_status": status}
        p.write_text(json.dumps(st))


def _rows(tmp_path, account):
    return {r["window"]: r for r in U.usage_rows(tmp_path, providers=["claude"], now=NOW) if r.get("account") == account}


def test_a_passed_weekly_reset_reads_zero_inferred_and_greyed(tmp_path):
    _snap(tmp_path, "parked", {"weekly": {"used_pct": 100.0, "resets_at": NOW - 9 * 3600}}, NOW - 16 * 3600,
          status="token expired (Claude Code refreshes it on its next use)")
    w = _rows(tmp_path, "parked")["weekly"]
    assert w["used_pct"] == 0.0 and w["inferred_reset"] is True and w["measured_used_pct"] == 100.0
    assert w["resets_at"] is None and w["reset_at"] == NOW - 9 * 3600
    assert w["stale"] is True                                   # inferred, not measured: still greyed
    assert w["measured_age_s"] == 16 * 3600
    assert w["reason"] == "reset 9 h ago, not re-measured for 16 h: token expired (Claude Code refreshes it on its next use)"


def test_a_5h_row_with_no_reset_time_is_reset_once_5h_have_passed(tmp_path):
    _snap(tmp_path, "old5", {"5h": {"used_pct": 40.0, "resets_at": None}}, NOW - 6 * 3600)
    _snap(tmp_path, "new5", {"5h": {"used_pct": 40.0, "resets_at": None}}, NOW - 4 * 3600)
    assert _rows(tmp_path, "old5")["5h"]["inferred_reset"] is True
    assert _rows(tmp_path, "old5")["5h"]["used_pct"] == 0.0
    assert _rows(tmp_path, "new5")["5h"].get("inferred_reset") is None     # may still be inside its window
    assert _rows(tmp_path, "new5")["5h"]["used_pct"] == 40.0


def test_a_future_reset_is_left_alone_and_still_carries_its_age(tmp_path):
    _snap(tmp_path, "live", {"weekly": {"used_pct": 61.0, "resets_at": NOW + 3600}}, NOW - 120, status="200")
    w = _rows(tmp_path, "live")["weekly"]
    assert w["used_pct"] == 61.0 and w.get("inferred_reset") is None and w["resets_at"] == NOW + 3600
    assert w["measured_age_s"] == 120 and "poll_status" not in w            # a 200 poll says nothing


def test_a_failed_poll_is_named_on_every_row_of_that_login(tmp_path):
    _snap(tmp_path, "expired", {"5h": {"used_pct": 10.0, "resets_at": NOW + 600},
                                "weekly": {"used_pct": 20.0, "resets_at": NOW + 7200}}, NOW - 3000,
          status="token expired")
    rows = _rows(tmp_path, "expired")
    assert {r["poll_status"] for r in rows.values()} == {"token expired"}
    assert all(r.get("inferred_reset") is None for r in rows.values())


def test_an_unreadable_poll_state_changes_nothing_but_the_status(tmp_path):
    _snap(tmp_path, "x", {"weekly": {"used_pct": 100.0, "resets_at": NOW - 60}}, NOW - 600)
    (U.claude_usage_dir(tmp_path) / "poll-state.json").write_text("{not json")
    w = _rows(tmp_path, "x")["weekly"]
    assert w["inferred_reset"] is True and "poll_status" not in w
    assert w["reason"] == "reset 1 min ago, not re-measured for 10 min"
